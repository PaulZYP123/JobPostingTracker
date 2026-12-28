"""Verification tests for V2 Roadmap Step 3: Notifications & Digest Delivery against MySQL."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from dotenv import load_dotenv
from fastapi.testclient import TestClient

from databases.jobs.repository import JobRepository, MySQLConfig
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.crawler.extractors import DiscoveryResult, RawJobCandidate
from services.crawler.tests.legacy_service import LegacyCrawlerService
from services.crawler.utils import compute_content_hash
from services.notification.app import create_app
from services.notification.models import ManualPipelineRequest
from services.notification.providers import (
    ConsoleFileEmailProvider,
    EmailDeliveryError,
    OutboundEmail,
    SendResult,
    UncertainDeliveryError,
)
from services.notification.service import NotificationService


REPO_ROOT = Path(__file__).resolve().parents[3]
load_dotenv(REPO_ROOT / ".env")


@pytest.fixture()
def repos():
    job_cfg = MySQLConfig.from_env(
        database_override=os.getenv("MYSQL_TEST_DATABASE", "jobalerts_jobs_test")
    )
    user_cfg = MySQLConfig.from_env(
        database_override=os.getenv("MYSQL_USERS_TEST_DATABASE", "jobalerts_users_test")
    )
    sub_cfg = MySQLConfig.from_env(
        database_override=os.getenv(
            "MYSQL_SUBSCRIPTIONS_TEST_DATABASE", "jobalerts_subscriptions_test"
        )
    )
    job_repo = JobRepository(config=job_cfg)
    user_repo = UserRepository(config=user_cfg)
    sub_repo = SubscriptionRepository(config=sub_cfg)
    job_repo.reset_tables()
    user_repo.reset_tables()
    sub_repo.reset_tables()
    yield job_repo, user_repo, sub_repo
    job_repo.reset_tables()
    user_repo.reset_tables()
    sub_repo.reset_tables()


class FakeFetcher:
    def __init__(self, responses: list[DiscoveryResult]) -> None:
        self._responses = list(responses)

    def discover(self, website: str, max_jobs: int | None = None) -> DiscoveryResult:
        return self._responses.pop(0)


class RecordingEmailProvider:
    name = "mock_email"

    def __init__(self, fail_modes: list[str] | None = None) -> None:
        self.fail_modes = list(fail_modes or [])
        self.sent_messages: list[OutboundEmail] = []

    def send(self, message: OutboundEmail) -> SendResult:
        mode = self.fail_modes.pop(0) if self.fail_modes else "ok"
        if mode == "fail":
            raise EmailDeliveryError("Simulated SMTP 550 temporary failure")
        if mode == "uncertain":
            raise UncertainDeliveryError("Simulated read timeout after provider accepted payload")
        self.sent_messages.append(message)
        return SendResult(
            provider_name=self.name,
            provider_message_id=f"msg-{len(self.sent_messages)}-{message.digest_id}",
        )


def _gh_candidate(job_id: int, title: str, first_published: str = "2026-11-01T00:00:00Z") -> RawJobCandidate:
    payload = {
        "id": job_id,
        "title": title,
        "absolute_url": f"https://boards.greenhouse.io/stripe/jobs/{job_id}",
        "location": {"name": "Remote"},
        "departments": [{"name": "Engineering"}],
        "first_published": first_published,
        "updated_at": first_published,
        "content": f"<p>{title}</p>",
    }
    raw = json.dumps(payload, sort_keys=True)
    return RawJobCandidate(
        unique_key=f"greenhouse:{job_id}",
        canonical_url=payload["absolute_url"],
        content_type="json",
        raw_content=raw,
        content_hash=compute_content_hash(raw),
        source_job_id=str(job_id),
        parser_hint="greenhouse",
    )


def test_complete_manual_flow_and_no_duplicate_resends(repos, tmp_path: Path) -> None:
    """Proves crawl -> extract -> store -> match -> email, and completed digests are never resent."""
    job_repo, user_repo, sub_repo = repos
    alice = user_repo.upsert_user(user_id="usr_alice", email="alice@example.com", display_name="Alice")
    bob = user_repo.upsert_user(user_id="usr_bob", email="bob@example.com", display_name="Bob")

    sub_repo.upsert_company(
        company_id="stripe", name="Stripe", career_url="https://boards.greenhouse.io/stripe"
    )
    # Subscribe BEFORE crawl so both users see newly crawled jobs
    sub_repo.subscribe(
        user_id=alice["id"],
        company_id="stripe",
        target_jobs=["Backend"],
        include_existing_jobs=False,
        subscribed_at="2026-12-01T00:00:00+00:00",
    )
    sub_repo.subscribe(
        user_id=bob["id"],
        company_id="stripe",
        target_jobs=["Sales"],
        include_existing_jobs=True,
        subscribed_at="2026-12-01T00:00:00+00:00",
    )

    c1 = _gh_candidate(1001, "Senior Backend Engineer")
    c2 = _gh_candidate(1002, "Account Executive, AI Sales")
    crawler = LegacyCrawlerService(
        repository=job_repo,
        fetcher=FakeFetcher(
            [DiscoveryResult(strategy_used="structured_api:greenhouse", candidates=[c1, c2], is_complete=True)]
        ),
    )
    provider = ConsoleFileEmailProvider(outbox_dir=tmp_path / "outbox")
    notifier = NotificationService(
        legacy_matching=True,
        job_repo=job_repo,
        user_repo=user_repo,
        sub_repo=sub_repo,
        email_provider=provider,
        crawler_service=crawler,
    )

    # 1. Run full manual pipeline: crawl -> extract -> store -> match -> email
    res = notifier.run_manual_pipeline(
        ManualPipelineRequest(crawl_companies=True, digest_key="2026-12-06")
    )
    assert len(res.crawled_companies) == 1  # 2 subscribers, only 1 crawl!
    assert res.crawled_companies[0].created_count == 2

    by_user = {d.user_id: d for d in res.deliveries}
    assert by_user["usr_alice"].status == "sent"
    assert [j.title for j in by_user["usr_alice"].jobs] == ["Senior Backend Engineer"]
    assert by_user["usr_bob"].status == "sent"
    assert [j.title for j in by_user["usr_bob"].jobs] == ["Account Executive, AI Sales"]

    # Persisted in User DB with exact included jobs and Unix timestamps
    alice_digest = user_repo.get_digest("digest:usr_alice:2026-12-06")
    assert alice_digest is not None
    assert alice_digest["status"] == "sent"
    assert isinstance(alice_digest["sent_at"], int)
    assert len(alice_digest["included_jobs"]) == 1

    alice_row = user_repo.get_user("usr_alice")
    assert alice_row is not None
    assert isinstance(alice_row["last_notified_at"], int)
    assert alice_row["last_notified_at"] == alice_digest["sent_at"]

    # 2. Re-sending the SAME completed digest_key MUST NOT resend!
    repeat_same_day = notifier.send_digest_for_user(user_id="usr_alice", digest_key="2026-12-06")
    assert repeat_same_day.status == "skipped_already_sent"

    # 3. Sending the NEXT day's digest with no new jobs MUST NOT re-include already delivered jobs!
    next_day = notifier.send_digest_for_user(user_id="usr_alice", digest_key="2026-12-07")
    assert next_day.status == "no_new_jobs"
    assert next_day.job_count == 0


def test_failed_delivery_can_be_retried_safely(repos) -> None:
    job_repo, user_repo, sub_repo = repos
    user_repo.upsert_user(user_id="usr_alice", email="alice@example.com")
    sub_repo.upsert_company(
        company_id="stripe", name="Stripe", career_url="https://boards.greenhouse.io/stripe"
    )
    sub_repo.subscribe(
        user_id="usr_alice",
        company_id="stripe",
        target_jobs=["Backend"],
        include_existing_jobs=True,
    )

    run_id = job_repo.start_crawl_run(
        company_id="stripe", company_name=["Stripe"], career_url="https://boards.greenhouse.io/stripe"
    )
    job_repo.upsert_job(
        company_id="stripe",
        company_name=["Stripe"],
        target_job=["Backend"],
        unique_key="greenhouse:2001",
        source_job_id="2001",
        canonical_url="https://stripe.com/jobs/2001",
        title="Backend Engineer",
        location="Remote",
        department="Engineering",
        employment_type=None,
        description_snippet=None,
        details={},
        content_hash="a" * 64,
        extraction_method="structured_api:greenhouse",
        posted_at="2026-12-01T00:00:00Z",
        crawl_run_id=run_id,
    )

    provider = RecordingEmailProvider(fail_modes=["fail", "ok"])
    notifier = NotificationService(
        legacy_matching=True,
        job_repo=job_repo,
        user_repo=user_repo,
        sub_repo=sub_repo,
        email_provider=provider,
    )

    # Attempt 1 fails -> persisted as 'failed' with exact job list
    r1 = notifier.send_digest_for_user(user_id="usr_alice", digest_key="2026-12-06")
    assert r1.status == "failed"
    assert user_repo.get_user("usr_alice")["last_notified_at"] is None
    assert len(provider.sent_messages) == 0
    stored = user_repo.get_digest("digest:usr_alice:2026-12-06")
    assert stored is not None and stored["status"] == "failed"
    assert len(stored["included_jobs"]) == 1

    # Retry succeeds using the same stable digest_id
    retries = notifier.retry_failed_digests(user_id="usr_alice")
    assert len(retries) == 1
    assert retries[0].status == "sent"
    assert user_repo.get_user("usr_alice")["last_notified_at"] == retries[0].sent_at
    assert retries[0].digest_id == "digest:usr_alice:2026-12-06"
    assert len(provider.sent_messages) == 1
    assert provider.sent_messages[0].digest_id == "digest:usr_alice:2026-12-06"

    # Retrying again finds 0 failed digests and does NOT resend
    assert notifier.retry_failed_digests(user_id="usr_alice") == []
    assert len(provider.sent_messages) == 1


def test_late_discovered_job_remains_eligible_for_next_digest_regardless_of_posted_at(repos) -> None:
    """Jobs discovered AFTER digest 1 (even with an older employer posted_at) appear in digest 2."""
    job_repo, user_repo, sub_repo = repos
    user_repo.upsert_user(user_id="usr_alice", email="alice@example.com")
    sub_repo.upsert_company(
        company_id="stripe", name="Stripe", career_url="https://boards.greenhouse.io/stripe"
    )
    sub_repo.subscribe(
        user_id="usr_alice",
        company_id="stripe",
        target_jobs=[],
        include_existing_jobs=False,
        subscribed_at="2026-12-05T00:00:00+00:00",
    )
    run_id = job_repo.start_crawl_run(
        company_id="stripe", company_name=["Stripe"], career_url="https://boards.greenhouse.io/stripe"
    )
    job_repo.upsert_job(
        company_id="stripe",
        company_name=["Stripe"],
        target_job=[],
        unique_key="greenhouse:3001",
        source_job_id="3001",
        canonical_url="https://stripe.com/jobs/3001",
        title="Early Discovery Role",
        location="Remote",
        department="Eng",
        employment_type=None,
        description_snippet=None,
        details={},
        content_hash="b" * 64,
        extraction_method="structured_api:greenhouse",
        posted_at="2026-12-01T00:00:00Z",
        crawl_run_id=run_id,
        observed_at="2026-12-06T09:05:00+00:00",
    )

    provider = RecordingEmailProvider()
    notifier = NotificationService(
        legacy_matching=True,
        job_repo=job_repo,
        user_repo=user_repo,
        sub_repo=sub_repo,
        email_provider=provider,
    )

    # 10:00 a.m. Digest 1 picks up job 3001
    d1 = notifier.send_digest_for_user(user_id="usr_alice", digest_key="2026-12-06")
    assert d1.status == "sent"
    assert [j.unique_key for j in d1.jobs] == ["greenhouse:3001"]

    # 10:15 a.m. Late-finishing crawl discovers job 3002 (whose employer posted_at is OLD: Nov 10!)
    job_repo.upsert_job(
        company_id="stripe",
        company_name=["Stripe"],
        target_job=[],
        unique_key="greenhouse:3002",
        source_job_id="3002",
        canonical_url="https://stripe.com/jobs/3002",
        title="Late Discovered Backdated Role",
        location="Remote",
        department="Eng",
        employment_type=None,
        description_snippet=None,
        details={},
        content_hash="c" * 64,
        extraction_method="structured_api:greenhouse",
        posted_at="2026-11-10T00:00:00Z",
        crawl_run_id=run_id,
        observed_at="2026-12-06T10:15:00+00:00",
    )

    # Next digest (2026-12-07) picks up ONLY job 3002 — not lost despite old posted_at!
    d2 = notifier.send_digest_for_user(user_id="usr_alice", digest_key="2026-12-07")
    assert d2.status == "sent"
    assert [j.unique_key for j in d2.jobs] == ["greenhouse:3002"]


def test_crash_after_send_marks_ambiguous_and_prevents_blind_resend(repos, monkeypatch) -> None:
    """If provider succeeds but recording sent status fails, mark ambiguous and refuse blind resend."""
    job_repo, user_repo, sub_repo = repos
    user_repo.upsert_user(user_id="usr_alice", email="alice@example.com")
    sub_repo.upsert_company(
        company_id="stripe", name="Stripe", career_url="https://boards.greenhouse.io/stripe"
    )
    sub_repo.subscribe(
        user_id="usr_alice", company_id="stripe", target_jobs=[], include_existing_jobs=True
    )
    run_id = job_repo.start_crawl_run(
        company_id="stripe", company_name=["Stripe"], career_url="https://boards.greenhouse.io/stripe"
    )
    job_repo.upsert_job(
        company_id="stripe",
        company_name=["Stripe"],
        target_job=[],
        unique_key="greenhouse:4001",
        source_job_id="4001",
        canonical_url="https://stripe.com/jobs/4001",
        title="Infrastructure Engineer",
        location="Remote",
        department="Eng",
        employment_type=None,
        description_snippet=None,
        details={},
        content_hash="d" * 64,
        extraction_method="structured_api:greenhouse",
        posted_at="2026-12-01T00:00:00Z",
        crawl_run_id=run_id,
    )

    provider = RecordingEmailProvider()
    notifier = NotificationService(
        legacy_matching=True,
        job_repo=job_repo,
        user_repo=user_repo,
        sub_repo=sub_repo,
        email_provider=provider,
    )

    # Simulate DB failure right after provider.send() succeeds
    def _boom(**kwargs: Any):
        raise RuntimeError("Simulated DB disconnect while recording sent status")

    monkeypatch.setattr(user_repo, "mark_digest_sent", _boom)

    r1 = notifier.send_digest_for_user(user_id="usr_alice", digest_key="2026-12-06")
    assert r1.status == "ambiguous"
    assert len(provider.sent_messages) == 1  # Provider DID send once!

    stored = user_repo.get_digest("digest:usr_alice:2026-12-06")
    assert stored is not None and stored["status"] == "ambiguous"

    # Subsequent send attempt MUST NOT blindly resend!
    r2 = notifier.send_digest_for_user(user_id="usr_alice", digest_key="2026-12-06")
    assert r2.status == "skipped_ambiguous"
    assert len(provider.sent_messages) == 1


def test_notification_http_api_health_and_digests(repos, tmp_path: Path) -> None:
    job_repo, user_repo, sub_repo = repos
    app = create_app(
        job_config=job_repo.config,
        user_config=user_repo.config,
        sub_config=sub_repo.config,
        email_provider=ConsoleFileEmailProvider(outbox_dir=tmp_path / "outbox"),
    )
    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["service"] == "notification"

    digests = client.get("/digests")
    assert digests.status_code == 200
    assert digests.json() == []


def _seed_jobs(repo, rows):
    """Create tied discovery times, including jobs older than the subscription."""
    with repo.session() as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO jobs (
                company_id, unique_key, title, location, is_active, company_name,
                target_job, canonical_url, department, details_json, content_hash,
                extraction_method, first_seen_at, last_seen_at, content_updated_at
            ) VALUES (%s, %s, %s, %s, %s, '["Company"]', '[]', 'https://example.org/jobs',
                'Engineering', '{}', 'hash', 'fixture', 100, 100, 100)
            """,
            rows,
        )


def test_first_digest_all_pages_with_company_specific_filters(repos):
    jobs, users, subs = repos
    users.upsert_user(user_id="alice", email="alice@example.org")
    for company in ("alpha", "beta", "disabled"):
        subs.upsert_company(company_id=company, name=company, career_url="https://example.org/jobs")
    subs.subscribe(user_id="alice", company_id="alpha", target_jobs=["Engineer", "Architect"],
                   target_locations=["New York", "Remote"], include_existing_jobs=False)
    subs.subscribe(user_id="alice", company_id="beta", target_jobs=["Sales"], target_locations="London")
    subs.subscribe(user_id="alice", company_id="disabled")
    subs.update_company("disabled", is_active=False)
    _seed_jobs(jobs, [
        *(("alpha", f"job-{i}", "Senior ENGINEER", "New   York, NY", True) for i in range(501)),
        ("alpha", "remote", "Architect", "remote", True),
        ("alpha", "department-only", "Recruiter", "Remote", True),
        ("alpha", "inactive", "Engineer", "Remote", False),
        ("alpha", "missing-location", "Engineer", None, True),
        ("alpha", "other-location", "Engineer", "London", True),
        ("beta", "job-0", "Sales Lead", "London", True),
        ("beta", "wrong-title", "Engineer", "London", True),
        ("disabled", "dead", "Engineer", "Remote", True),
        ("unfollowed", "other", "Engineer", "Remote", True),
    ])
    provider = RecordingEmailProvider()
    service = NotificationService(legacy_matching=True, job_repo=jobs, user_repo=users, sub_repo=subs, email_provider=provider)
    first = service.send_digest_for_user(user_id="alice", digest_key="2026-12-13-09")
    expected = {("alpha", f"job-{i}") for i in range(501)} | {("alpha", "remote"), ("beta", "job-0")}
    assert first.status == "sent" and first.job_count == len(expected)
    assert {(j.company_id, j.unique_key) for j in first.jobs} == expected
    assert users.list_delivered_job_keys("alice") == expected
    assert service.send_digest_for_user(user_id="alice", digest_key="2026-12-13-11").status == "no_new_jobs"
    assert len(provider.sent_messages) == 1
    assert users.get_user("alice")["last_notified_at"] == first.sent_at
    assert users.get_digest("digest:alice:2026-12-13-11") is None


def test_job_discovered_inside_send_is_delivered_next_time(repos):
    jobs, users, subs = repos
    users.upsert_user(user_id="alice", email="alice@example.org")
    subs.upsert_company(company_id="acme", name="Acme", career_url="https://example.org/jobs")
    subs.subscribe(user_id="alice", company_id="acme")
    _seed_jobs(jobs, [("acme", "early", "First job", None, True)])

    class InsertDuringSend(RecordingEmailProvider):
        def send(self, message):
            if not self.sent_messages:
                assert users.get_user("alice")["last_notified_at"] is None
                _seed_jobs(jobs, [("acme", "late", "Second job", "Remote", True)])
            return super().send(message)

    provider = InsertDuringSend()
    service = NotificationService(legacy_matching=True, job_repo=jobs, user_repo=users, sub_repo=subs, email_provider=provider)
    first = service.send_digest_for_user(user_id="alice", digest_key="09")
    second = service.send_digest_for_user(user_id="alice", digest_key="11")
    assert [j.unique_key for j in first.jobs] == ["early"]
    assert [j.unique_key for j in second.jobs] == ["late"]
    assert second.jobs[0].first_seen_at <= first.sent_at
    assert len(provider.sent_messages) == 2


def test_failed_digest_retry_excludes_inactive_and_already_delivered_jobs(repos):
    jobs, users, subs = repos
    users.upsert_user(user_id="alice", email="alice@example.org")
    subs.upsert_company(company_id="acme", name="Acme", career_url="https://example.org/jobs")
    subs.subscribe(user_id="alice", company_id="acme")
    _seed_jobs(jobs, [("acme", key, "Analyst", None, True) for key in ("closed", "open")])
    provider = RecordingEmailProvider(fail_modes=["fail", "fail"])
    service = NotificationService(legacy_matching=True, job_repo=jobs, user_repo=users, sub_repo=subs, email_provider=provider)
    failed = service.send_digest_for_user(user_id="alice", digest_key="09")
    assert failed.status == "failed"
    run = jobs.start_crawl_run(company_id="acme", company_name=["Acme"], career_url="https://example.org/jobs")
    jobs.mark_missing_jobs_inactive(company_id="acme", seen_unique_keys={"open"}, crawl_run_id=run)
    retry, = service.retry_failed_digests(user_id="alice")
    assert retry.status == "failed" and [j.unique_key for j in retry.jobs] == ["open"]
    assert users.get_user("alice")["last_notified_at"] is None
    assert service.send_digest_for_user(user_id="alice", digest_key="11").status == "sent"
    assert service.retry_failed_digests(user_id="alice")[0].status == "no_new_jobs"
    assert len(provider.sent_messages) == 1


def test_digest_reaches_matching_job_beyond_500_listings(repos):
    """Task 11: Seed >500 active listings with the only match strictly beyond row 500."""
    jobs, users, subs = repos
    users.upsert_user(user_id="alice_500", email="alice500@example.org")
    subs.upsert_company(company_id="bigco", name="BigCo", career_url="https://example.org/bigco")
    subs.subscribe(user_id="alice_500", company_id="bigco", target_jobs=["Staff Rust Engineer"])

    rows = [
        ("bigco", f"nonmatch-{i:04d}", f"Account Executive #{i}", "Austin, TX", True)
        for i in range(550)
    ]
    rows.append(("bigco", "match-0551", "Staff Rust Engineer", "Remote", True))
    _seed_jobs(jobs, rows)

    provider = RecordingEmailProvider()
    service = NotificationService(
        legacy_matching=True,
        job_repo=jobs, user_repo=users, sub_repo=subs, email_provider=provider, job_page_size=200
    )
    res = service.send_digest_for_user(user_id="alice_500", digest_key="2026-12-14-01")
    assert res.status == "sent"
    assert res.job_count == 1
    assert [j.unique_key for j in res.jobs] == ["match-0551"]
    assert service.last_selection_metrics["rows_scanned"] == 551
    assert service.last_selection_metrics["pages_fetched"] == 3


def test_digest_pagination_tied_timestamps_across_page_boundaries_no_dupes_or_skips(repos):
    """Task 11: Tied sort timestamps straddling multiple page boundaries return each row once."""
    jobs, users, subs = repos
    users.upsert_user(user_id="bob_ties", email="bobties@example.org")
    subs.upsert_company(company_id="tieco", name="TieCo", career_url="https://example.org/tieco")
    subs.subscribe(user_id="bob_ties", company_id="tieco", target_jobs=["Engineer"])

    # 250 eligible records across 3 tied first_seen_at groups crossing 40-row page boundaries
    with jobs.session() as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO jobs (
                company_id, unique_key, title, location, is_active, company_name,
                target_job, canonical_url, department, details_json, content_hash,
                extraction_method, first_seen_at, last_seen_at, content_updated_at
            ) VALUES (%s, %s, %s, %s, TRUE, '["TieCo"]', '[]', %s,
                'Engineering', '{}', 'hash', 'fixture', %s, %s, %s)
            """,
            [
                (
                    "tieco",
                    f"tie-job-{i:03d}",
                    f"Software Engineer #{i}",
                    "Remote",
                    f"https://example.org/tieco/jobs/{i}",
                    1000 + (i // 85) * 1000,
                    1000 + (i // 85) * 1000,
                    1000 + (i // 85) * 1000,
                )
                for i in range(250)
            ],
        )

    provider = RecordingEmailProvider()
    service = NotificationService(
        legacy_matching=True,
        job_repo=jobs, user_repo=users, sub_repo=subs, email_provider=provider, job_page_size=40
    )
    selected = service.select_eligible_jobs_for_user("bob_ties")
    keys = [j["unique_key"] for j in selected]
    assert len(keys) == 250
    assert len(set(keys)) == 250
    assert set(keys) == {f"tie-job-{i:03d}" for i in range(250)}
    assert service.last_selection_metrics["pages_fetched"] == 7
    assert service.last_selection_metrics["rows_scanned"] == 250
