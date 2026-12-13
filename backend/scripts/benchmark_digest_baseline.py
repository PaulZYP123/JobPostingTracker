#!/usr/bin/env python3
"""Capture pre-index-tuning PostgreSQL digest query & queue baseline for Teammate B (Task 11).

Runs strictly against isolated *_test databases so production data is never touched,
and cleans up seeded benchmark rows when finished.
"""

from __future__ import annotations

import json
import os
import statistics
import time
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(REPO_ROOT / ".env")

from databases.db import DatabaseConfig
from databases.jobs.repository import JobRepository
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.notification.providers import OutboundEmail, SendResult
from services.notification.service import NotificationService


class _NoopEmailProvider:
    name = "noop_benchmark"

    def send(self, message: OutboundEmail) -> SendResult:
        return SendResult(provider_name=self.name, provider_message_id="bench-msg")


def main() -> None:
    job_repo = JobRepository(
        config=DatabaseConfig.from_env(database_override=os.getenv("MYSQL_TEST_DATABASE", "jobalerts_jobs_test"))
    )
    user_repo = UserRepository(
        config=DatabaseConfig.from_env(database_override=os.getenv("MYSQL_USERS_TEST_DATABASE", "jobalerts_users_test"))
    )
    sub_repo = SubscriptionRepository(
        config=DatabaseConfig.from_env(
            database_override=os.getenv("MYSQL_SUBSCRIPTIONS_TEST_DATABASE", "jobalerts_subscriptions_test")
        )
    )

    for repo in (job_repo, user_repo, sub_repo):
        repo.reset_tables()

    try:
        # Seed representative dataset:
        # - 4 active companies, 2,000 total jobs (megaco: 1,000 active + 200 inactive; 3 other cos: 800 active)
        # - Tied first_seen_at clusters spanning page boundaries
        # - 10 users with subscriptions; target user follows megaco + midco with 150 prior delivered jobs
        companies = [
            ("megaco", "MegaCo", "https://boards.greenhouse.io/megaco"),
            ("midco", "MidCo", "https://boards.greenhouse.io/midco"),
            ("smallco", "SmallCo", "https://boards.greenhouse.io/smallco"),
            ("otherco", "OtherCo", "https://boards.greenhouse.io/otherco"),
        ]
        for cid, cname, url in companies:
            sub_repo.upsert_company(company_id=cid, name=cname, career_url=url)

        rows = []
        base_ts = 1797000000
        # 1,000 active + 200 inactive jobs for megaco (with matches beyond row 500!)
        for i in range(1200):
            active = i < 1000
            title = "Senior Software Engineer" if (i % 10 == 0 or i == 999) else f"Operations Specialist {i}"
            loc = "San Francisco, CA" if i % 2 == 0 else "Remote"
            ts = base_ts + (i // 250) * 3600  # tied timestamps in 250-row blocks
            rows.append((
                "megaco", f"megaco-job-{i:04d}", title, loc, active,
                '["MegaCo"]', '[]', f"https://boards.greenhouse.io/megaco/jobs/{i}",
                "Engineering", "{}", f"hash-{i:04d}", "structured_api:greenhouse",
                ts, ts, ts,
            ))
        for cid, count in (("midco", 400), ("smallco", 250), ("otherco", 150)):
            for i in range(count):
                title = "Backend Engineer" if i % 8 == 0 else f"Product Designer {i}"
                ts = base_ts + (i // 100) * 3600
                rows.append((
                    cid, f"{cid}-job-{i:04d}", title, "New York, NY", True,
                    json.dumps([cid]), "[]", f"https://boards.greenhouse.io/{cid}/jobs/{i}",
                    "Engineering", "{}", f"hash-{cid}-{i:04d}", "structured_api:greenhouse",
                    ts, ts, ts,
                ))

        with job_repo.session() as conn, conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO jobs (
                    company_id, unique_key, title, location, is_active, company_name,
                    target_job, canonical_url, department, details_json, content_hash,
                    extraction_method, first_seen_at, last_seen_at, content_updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                rows,
            )
            cur.execute("ANALYZE jobs")

        for u in range(10):
            uid = f"bench_usr_{u:02d}"
            user_repo.upsert_user(user_id=uid, email=f"{uid}@example.org")
            sub_repo.subscribe(
                user_id=uid,
                company_id="megaco",
                target_jobs=["Software Engineer"],
                target_locations=["San Francisco", "Remote"],
            )
            if u < 5:
                sub_repo.subscribe(
                    user_id=uid,
                    company_id="midco",
                    target_jobs=["Backend Engineer"],
                    target_locations=["New York"],
                )

        # Seed 150 previously delivered jobs for bench_usr_00
        _, prior_digest = user_repo.create_or_get_digest(
            digest_id="bench-prior-digest",
            user_id="bench_usr_00",
            scheduled_for="2026-12-13-01",
            job_refs=[("megaco", f"megaco-job-{i:04d}") for i in range(150)],
        )
        user_repo.mark_digest_sent(digest_id=prior_digest["id"], provider_message_id="bench-prior")

        # Capture existing PostgreSQL indexes & EXPLAIN (ANALYZE, BUFFERS) plans
        with job_repo._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'jobs' ORDER BY indexname")
            job_indexes = cur.fetchall()

            cur.execute(
                """
                EXPLAIN (ANALYZE, BUFFERS)
                SELECT * FROM jobs
                WHERE company_id = %s AND is_active = TRUE AND id > %s
                ORDER BY id LIMIT %s
                """,
                ("megaco", 0, 200),
            )
            plan_page1 = [list(r.values())[0] for r in cur.fetchall()]

            cur.execute("SELECT id FROM jobs WHERE company_id = 'megaco' AND is_active = TRUE ORDER BY id OFFSET 799 LIMIT 1")
            cursor_p5 = int(cur.fetchone()["id"])
            cur.execute(
                """
                EXPLAIN (ANALYZE, BUFFERS)
                SELECT * FROM jobs
                WHERE company_id = %s AND is_active = TRUE AND id > %s
                ORDER BY id LIMIT %s
                """,
                ("megaco", cursor_p5, 200),
            )
            plan_page5 = [list(r.values())[0] for r in cur.fetchall()]

            cur.execute(
                "EXPLAIN (ANALYZE, BUFFERS) SELECT unique_key, canonical_url FROM jobs WHERE company_id = %s",
                ("megaco",),
            )
            plan_crawl_urls = [list(r.values())[0] for r in cur.fetchall()]

        # Benchmark select_eligible_jobs_for_user across 10 runs with page_size=200
        svc = NotificationService(
            job_repo=job_repo,
            user_repo=user_repo,
            sub_repo=sub_repo,
            email_provider=_NoopEmailProvider(),
            job_page_size=200,
        )
        timings_ms = []
        last_metrics = {}
        matched_count = 0
        for _ in range(10):
            t0 = time.perf_counter()
            matched = svc.select_eligible_jobs_for_user("bench_usr_00")
            timings_ms.append(round((time.perf_counter() - t0) * 1000.0, 2))
            matched_count = len(matched)
            last_metrics = dict(svc.last_selection_metrics)

        # Verify match beyond 500th listing made it in
        assert any(j["unique_key"] == "megaco-job-0999" for j in matched), "Row 999 missing!"

        report = {
            "dataset": {
                "total_jobs": 2000,
                "megaco_active": 1000,
                "megaco_inactive": 200,
                "midco_active": 400,
                "smallco_active": 250,
                "otherco_active": 150,
                "prior_delivered_for_target_user": 150,
            },
            "existing_jobs_indexes": job_indexes,
            "select_eligible_jobs_runs_ms": timings_ms,
            "select_summary_ms": {
                "min": min(timings_ms),
                "p50": round(statistics.median(timings_ms), 2),
                "p95": sorted(timings_ms)[int(0.95 * (len(timings_ms) - 1))],
                "max": max(timings_ms),
            },
            "last_selection_metrics": last_metrics,
            "matched_count": matched_count,
            "explain_iter_active_jobs_page1": plan_page1,
            "explain_iter_active_jobs_page5": plan_page5,
            "explain_crawl_urls_by_key": plan_crawl_urls,
        }
        print(json.dumps(report, indent=2))
    finally:
        for repo in (job_repo, user_repo, sub_repo):
            repo.reset_tables()


if __name__ == "__main__":
    main()
