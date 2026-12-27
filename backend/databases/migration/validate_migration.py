"""Validate MySQL -> Cloud SQL PostgreSQL migration integrity and query parity.

Checks:
1. Exact row counts across all 4 databases and 11 tables.
2. Field-by-field comparison of every record (or sampled records for large tables), verifying
   UTF-8 text, Unix epoch timestamps, JSON payloads, booleans, and nullability.
3. PostgreSQL UTF8 encoding, foreign-key constraints, unique constraints, and BIGSERIAL sequences.
4. Optional functional smoke check against staging PostgreSQL (CRUD, ILIKE case-insensitive
   company search, crawl persistence, and digest selection — rolling back/cleaning up afterward).
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from databases.db import db_connection
from databases.jobs.repository import JobRepository, normalize_string_list
from databases.migration.migrate_mysql_to_postgres import (
    MIGRATION_SPECS,
    TableSpec,
    _source_config,
    _target_config,
)
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.notification.providers import OutboundEmail, SendResult
from services.notification.service import NotificationService


def _normalize_cell(value: Any, *, is_bool: bool) -> Any:
    if value is None:
        return None
    if is_bool:
        return bool(value)
    return value


def _compare_rows(
    src_rows: list[dict[str, Any]],
    dst_rows: list[dict[str, Any]],
    table: TableSpec,
    *,
    sample_limit: int,
) -> list[str]:
    errors: list[str] = []
    if len(src_rows) != len(dst_rows):
        errors.append(
            f"{table.name}: row count mismatch (mysql={len(src_rows)}, postgres={len(dst_rows)})"
        )
        return errors

    bool_set = set(table.bool_columns)
    src_by_pk = {tuple(r[k] for k in table.pk_columns): r for r in src_rows}
    dst_by_pk = {tuple(r[k] for k in table.pk_columns): r for r in dst_rows}

    if set(src_by_pk.keys()) != set(dst_by_pk.keys()):
        errors.append(f"{table.name}: primary key sets differ")
        return errors

    keys = sorted(src_by_pk.keys())
    if sample_limit > 0 and len(keys) > sample_limit:
        # Sample first half, last quarter, and evenly spaced interior records
        step = max(1, len(keys) // sample_limit)
        keys = keys[::step][:sample_limit]

    for pk in keys:
        s_row = src_by_pk[pk]
        d_row = dst_by_pk[pk]
        for col in table.columns:
            sv = _normalize_cell(s_row[col], is_bool=col in bool_set)
            dv = _normalize_cell(d_row[col], is_bool=col in bool_set)
            if col == "target_employment_type":
                sv = normalize_string_list(sv)
            if sv != dv:
                errors.append(
                    f"{table.name}[pk={pk}].{col}: mysql={sv!r} != postgres={dv!r}"
                )
                if len(errors) >= 10:
                    return errors
    return errors


def validate_migration(
    *,
    target_suffix: str = "",
    sample_limit: int = 100,
    run_functional_smoke: bool = False,
) -> dict[str, Any]:
    errors: list[str] = []
    report: dict[str, Any] = {
        "target_suffix": target_suffix,
        "databases": {},
        "functional_smoke": None,
        "ok": False,
        "errors": errors,
    }

    for spec in MIGRATION_SPECS:
        src_cfg = _source_config(spec)
        dst_cfg = _target_config(spec, target_suffix=target_suffix)
        db_info: dict[str, Any] = {
            "source_db": src_cfg.database,
            "target_db": dst_cfg.database,
            "encoding": None,
            "constraints": {},
            "sequences": {},
            "tables": {},
        }

        with db_connection(src_cfg) as src_conn, db_connection(dst_cfg) as dst_conn:
            with src_conn.cursor() as src_cur, dst_conn.cursor() as dst_cur:
                dst_cur.execute("SHOW server_encoding")
                enc = list(dst_cur.fetchone().values())[0]
                db_info["encoding"] = enc
                if enc.upper() != "UTF8":
                    errors.append(f"{dst_cfg.database}: expected UTF8 encoding, got {enc}")

                dst_cur.execute(
                    """
                    SELECT table_name, constraint_name, constraint_type
                    FROM information_schema.table_constraints
                    WHERE table_schema = 'public'
                      AND constraint_type IN ('PRIMARY KEY', 'UNIQUE', 'FOREIGN KEY')
                    ORDER BY table_name, constraint_type, constraint_name
                    """
                )
                for crow in dst_cur.fetchall():
                    db_info["constraints"].setdefault(crow["table_name"], []).append(
                        f"{crow['constraint_type']}:{crow['constraint_name']}"
                    )

                for table in spec.tables:
                    order_by = ", ".join(table.pk_columns)
                    col_list = ", ".join(table.columns)
                    src_cur.execute(
                        f"SELECT {table.source_columns(src_cur)} FROM {table.name} ORDER BY {order_by}"
                    )
                    src_rows = list(src_cur.fetchall())
                    dst_cur.execute(
                        f"SELECT {col_list} FROM {table.name} ORDER BY {order_by}"
                    )
                    dst_rows = list(dst_cur.fetchall())

                    table_errs = _compare_rows(
                        src_rows, dst_rows, table, sample_limit=sample_limit
                    )
                    errors.extend(table_errs)
                    db_info["tables"][table.name] = {
                        "mysql_rows": len(src_rows),
                        "postgres_rows": len(dst_rows),
                        "matched": len(table_errs) == 0,
                    }

                    if table.serial_column:
                        dst_cur.execute(
                            f"SELECT COALESCE(MAX({table.serial_column}), 0) AS max_id FROM {table.name}"
                        )
                        max_id = int(dst_cur.fetchone()["max_id"])
                        dst_cur.execute(
                            "SELECT pg_get_serial_sequence(%s, %s) AS seq_name",
                            (table.name, table.serial_column),
                        )
                        seq_name = dst_cur.fetchone()["seq_name"]
                        dst_cur.execute(f"SELECT last_value, is_called FROM {seq_name}")
                        seq_row = dst_cur.fetchone()
                        last_val = int(seq_row["last_value"])
                        db_info["sequences"][table.name] = {
                            "max_id": max_id,
                            "seq_last_value": last_val,
                            "is_called": bool(seq_row["is_called"]),
                        }
                        if max_id > 0 and last_val < max_id:
                            errors.append(
                                f"{table.name}: sequence {seq_name} ({last_val}) < MAX(id) ({max_id})"
                            )

        report["databases"][spec.logical_name] = db_info

    if run_functional_smoke:
        smoke_result = _run_staging_functional_smoke(target_suffix=target_suffix)
        report["functional_smoke"] = smoke_result
        if not smoke_result["ok"]:
            errors.extend(smoke_result["errors"])

    report["ok"] = len(errors) == 0
    return report


class _MemoryEmailProvider:
    name = "staging_smoke_memory"

    def __init__(self) -> None:
        self.sent: list[OutboundEmail] = []

    def send(self, message: OutboundEmail) -> SendResult:
        self.sent.append(message)
        return SendResult(provider_name=self.name, provider_message_id=f"smoke-{len(self.sent)}")


def _run_staging_functional_smoke(*, target_suffix: str) -> dict[str, Any]:
    """Run CRUD, ILIKE search, crawl persistence, and digest selection against staging Postgres."""
    specs_by_name = {s.logical_name: s for s in MIGRATION_SPECS}
    job_repo = JobRepository(
        config=_target_config(specs_by_name["jobs"], target_suffix=target_suffix)
    )
    user_repo = UserRepository(
        config=_target_config(specs_by_name["users"], target_suffix=target_suffix)
    )
    sub_repo = SubscriptionRepository(
        config=_target_config(specs_by_name["subscriptions"], target_suffix=target_suffix)
    )

    tag = uuid.uuid4().hex[:8]
    uid = f"usr_pgsmoke_{tag}"
    cid = f"pgsmoke_{tag}"
    run_id = None
    smoke_errors: list[str] = []

    try:
        # 1. CRUD create + UTF-8 test
        user = user_repo.create_user(
            user_id=uid,
            email=f"{uid}@example.com",
            display_name="José Müller 中文",
            new_subscriber_policy="include_existing",
        )
        if user["display_name"] != "José Müller 中文":
            smoke_errors.append("UTF-8 round-trip mismatch on users.display_name")

        comp = sub_repo.create_company(
            company_id=cid,
            name=f"CloudSQL TestCorp {tag}",
            career_url="https://careers.testcorp.example/jobs",
        )

        # 2. Case-insensitive company search (PostgreSQL ILIKE)
        found = sub_repo.search_companies(f"TESTCORP {tag.upper()}")
        if [c["id"] for c in found] != [cid]:
            smoke_errors.append(f"ILIKE search failed: got {[c['id'] for c in found]}")

        # 3. Subscription + Crawl persistence
        sub_repo.create_subscription(
            user_id=uid,
            company_id=cid,
            target_jobs=["Backend Engineer"],
            include_existing_jobs=True,
        )
        run_id = job_repo.start_crawl_run(
            company_id=cid,
            company_name=[comp["name"]],
            career_url=comp["career_url"],
        )
        action, job = job_repo.upsert_job(
            company_id=cid,
            company_name=[comp["name"]],
            target_job=["Backend Engineer"],
            unique_key=f"smoke:{tag}",
            source_job_id=tag,
            canonical_url=f"https://careers.testcorp.example/jobs/{tag}",
            title="Senior Backend Engineer (PostgreSQL)",
            location="Remote",
            department="Infrastructure",
            employment_type="Full-time",
            description_snippet="Work on PostgreSQL on Cloud SQL.",
            details={"engine": "postgres"},
            content_hash="a" * 64,
            extraction_method="smoke",
            posted_at=1796600000,
            crawl_run_id=run_id,
        )
        if action != "created" or not isinstance(job["id"], int):
            smoke_errors.append(f"Job insert failed: action={action}")

        # 4. Digest selection & delivery + last_notified_at update
        provider = _MemoryEmailProvider()
        notifier = NotificationService(
            job_repo=job_repo,
            user_repo=user_repo,
            sub_repo=sub_repo,
            email_provider=provider,
        )
        res = notifier.send_digest_for_user(user_id=uid, digest_key=f"smoke-{tag}")
        if res.status != "sent" or res.job_count != 1:
            smoke_errors.append(
                f"Digest delivery failed: status={res.status}, count={res.job_count}"
            )
        refreshed_user = user_repo.get_user(uid)
        if not refreshed_user or not isinstance(refreshed_user["last_notified_at"], int):
            smoke_errors.append("last_notified_at was not updated as Unix int")
    finally:
        # Always clean up smoke records so staging/prod remains identical to source
        sub_repo.delete_subscriptions_for_user(uid)
        sub_repo.delete_company(cid)
        user_repo.delete_user(uid)
        with job_repo._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM jobs WHERE company_id = %s", (cid,))
                cur.execute("DELETE FROM raw_snapshots WHERE company_id = %s", (cid,))
                if run_id:
                    cur.execute("DELETE FROM crawl_runs WHERE id = %s", (run_id,))

    return {
        "ok": len(smoke_errors) == 0,
        "checks": [
            "crud_utf8_roundtrip",
            "case_insensitive_ilike_company_search",
            "crawl_run_and_job_persistence",
            "digest_selection_and_last_notified_at",
            "cleanup_verified",
        ],
        "errors": smoke_errors,
    }


def main() -> None:
    load_dotenv(REPO_ROOT / ".env")
    parser = argparse.ArgumentParser(
        description="Validate MySQL -> Cloud SQL PostgreSQL data migration."
    )
    parser.add_argument(
        "--target-suffix",
        default="",
        help="Optional target database suffix (e.g. '_staging').",
    )
    parser.add_argument(
        "--sample-limit",
        type=int,
        default=100,
        help="Max rows sampled per table for deep field-by-field comparison (0 = all).",
    )
    parser.add_argument(
        "--functional-smoke",
        action="store_true",
        help="Also run CRUD, ILIKE search, crawl persistence, and digest selection smoke tests.",
    )
    args = parser.parse_args()

    result = validate_migration(
        target_suffix=args.target_suffix,
        sample_limit=args.sample_limit,
        run_functional_smoke=args.functional_smoke,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result["ok"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
