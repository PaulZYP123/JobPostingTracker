"""V6 Task 7: Verification-gated, idempotent Job Reconciliation."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any, Optional, Sequence
from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import ValidationError
import soupsieve

from databases.db import DatabaseConfig, db_connection
from databases.jobs.repository import (
    normalize_string_list,
    normalize_unique_key,
    to_unix_timestamp,
    utc_now_unix,
)
from databases.normalization import clean_url_for_storage, normalize_url_key
from databases.subscriptions.repository import SubscriptionRepository
from services.site_access import SiteAccessError

from .blueprint_discovery import validate_candidate_blueprint
from .blueprints import Blueprint
from .utils import compute_content_hash
from .verification import VerificationOutcome, VerificationResult

UNPROMOTABLE_PAGING_REASONS = frozenset({
    "repeated_cursor",
    "repeated_request",
    "duplicate_page",
    "failed_fetch",
    "pagination_discovery_failed",
})


@dataclass(frozen=True)
class ReconciliationResult:
    run_id: str
    company_id: str
    outcome: VerificationOutcome
    applied: bool
    deduplicated: bool
    created_count: int = 0
    updated_count: int = 0
    unchanged_count: int = 0
    deactivated_count: int = 0
    active_job_count: int = 0
    promoted_blueprint_version: Optional[int] = None
    previous_blueprint_version: Optional[int] = None
    blueprint_version: Optional[int] = None
    crawl_status: str = "completed"
    jobs: list[dict[str, Any]] = field(default_factory=list)
    error_message: Optional[str] = None


def is_candidate_promotable(
    candidate_blueprint: dict[str, Any],
    *,
    website: str,
    final_url: str,
    permitted_hosts: Optional[set[str]],
    verification: VerificationResult,
    stop_reason: Optional[str] = None,
) -> tuple[bool, str]:
    """Promote a replacement blueprint only after schema, scope, paging, and verification pass."""
    if verification.outcome == "INVALID":
        return False, f"Verification returned INVALID: {verification.reason}"

    effective_stop = stop_reason or verification.stop_reason
    if effective_stop in UNPROMOTABLE_PAGING_REASONS:
        return False, f"Candidate paging failed verification: {effective_stop}"

    try:
        if permitted_hosts is not None:
            validate_candidate_blueprint(
                candidate_blueprint,
                website=website,
                final_url=final_url,
                permitted_hosts=permitted_hosts,
            )
        else:
            rule = Blueprint.model_validate(candidate_blueprint)
            rule.scoped(website)
            rule.scoped(final_url)
    except (ValidationError, ValueError, soupsieve.SelectorSyntaxError, SiteAccessError) as exc:
        return False, f"Candidate scope/schema failed verification: {exc}"

    return True, "verified"


def _locations(job):
    # Legacy rows may still have only the scalar display value.
    return job.get("locations") or (job["location"].split(" | ") if job.get("location") else [])


def _compute_job_content_hash(payload: dict[str, Any]) -> str:
    canonical = {
        "title": payload.get("title"),
        "canonical_url": payload.get("canonical_url"),
        "source_job_id": payload.get("source_job_id"),
        "location": payload.get("location"),
        "locations": payload.get("locations"),
        "qualifications": payload.get("qualifications"),
        "department": payload.get("department"),
        "employment_type": payload.get("employment_type"),
        "description_snippet": payload.get("description_snippet"),
        "details": payload.get("details") or {},
        "posted_at": to_unix_timestamp(payload.get("posted_at")),
    }
    return compute_content_hash(json.dumps(canonical, sort_keys=True, ensure_ascii=False))


def _deserialize_job_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["company_name"] = normalize_string_list(out.get("company_name"))
    out["target_job"] = normalize_string_list(out.get("target_job"))
    raw_details = out.pop("details_json", "{}")
    if isinstance(raw_details, str):
        try:
            out["details"] = json.loads(raw_details)
        except json.JSONDecodeError:
            out["details"] = {}
    elif isinstance(raw_details, dict):
        out["details"] = raw_details
    else:
        out["details"] = {}
    out["is_active"] = bool(out.get("is_active"))
    return out


def deliver_site_metadata(config: DatabaseConfig, sites: SubscriptionRepository, company_id: str) -> None:
    """Drain committed outcomes in order, acknowledging only after the site DB commits."""
    while True:
        with db_connection(config) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (company_id,))
            row = conn.execute(
                """SELECT r.id, r.verification_status, r.discovered_count, r.reconciled_at
                   FROM pending_site_metadata p JOIN crawl_runs r ON r.id=p.run_id
                   WHERE r.company_id=%s ORDER BY p.sequence_id LIMIT 1 FOR UPDATE OF p""",
                (company_id,),
            ).fetchone()
            if not row:
                return
            sites.record_crawl_metadata(
                company_id, run_id=row["id"], outcome=row["verification_status"],
                observed_job_count=row["discovered_count"], crawled_at=row["reconciled_at"],
            )
            conn.execute("DELETE FROM pending_site_metadata WHERE run_id=%s", (row["id"],))


def deliver_all_pending_site_metadata(
    config: DatabaseConfig,
    sites: SubscriptionRepository,
    *,
    limit: int = 50,
) -> int:
    """Drain committed site metadata rows across all companies (used by pending-work recovery)."""
    if not config.is_postgres:
        return 0
    with db_connection(config) as conn:
        rows = conn.execute(
            """SELECT DISTINCT r.company_id
               FROM pending_site_metadata p JOIN crawl_runs r ON r.id=p.run_id
               ORDER BY r.company_id ASC LIMIT %s""",
            (limit,),
        ).fetchall()
    delivered = 0
    for row in rows:
        cid = row["company_id"]
        with db_connection(config) as conn:
            before = conn.execute(
                """SELECT count(*) AS cnt
                   FROM pending_site_metadata p JOIN crawl_runs r ON r.id=p.run_id
                   WHERE r.company_id=%s""",
                (cid,),
            ).fetchone()["cnt"]
        deliver_site_metadata(config, sites, cid)
        with db_connection(config) as conn:
            after = conn.execute(
                """SELECT count(*) AS cnt
                   FROM pending_site_metadata p JOIN crawl_runs r ON r.id=p.run_id
                   WHERE r.company_id=%s""",
                (cid,),
            ).fetchone()["cnt"]
        delivered += max(0, int(before) - int(after))
    return delivered


def reconcile_crawl_run(
    *,
    config: DatabaseConfig,
    sub_repo: Optional[SubscriptionRepository],
    run_id: str,
    company_id: str,
    company_name: Sequence[str],
    career_url: str,
    verification: VerificationResult,
    source_evidence: dict[str, Any],
    target_job: Optional[Sequence[str]] = None,
    blueprint_version: Optional[int] = None,
    candidate_blueprint: Optional[dict[str, Any]] = None,
    candidate_version: Optional[int] = None,
    permitted_hosts: Optional[set[str]] = None,
    extraction_method: Optional[str] = None,
    observed_at: Optional[int] = None,
    lease_token: Optional[UUID] = None,
    expected_batch: Optional[int] = None,
    expected_checkpoint: Optional[dict[str, Any]] = None,
    stage_jobs_for_run: Optional[list[dict[str, Any]]] = None,
) -> ReconciliationResult:
    """Atomically reconcile verified crawl results into Jobs DB, Blueprints, and Career Site metadata once per run_id."""
    if not config.is_postgres:
        raise ValueError("V6 Job Reconciliation requires PostgreSQL")

    if sub_repo is not None:
        deliver_site_metadata(config, sub_repo, company_id)
    ts = observed_at if observed_at is not None else utc_now_unix()
    company_list = normalize_string_list(company_name)
    target_list = normalize_string_list(target_job)
    method = extraction_method or f"blueprint:{source_evidence.get('type', 'unknown')}"
    final_url = str(source_evidence.get("site_url") or source_evidence.get("url") or career_url)
    effective_stop = (
        verification.stop_reason
        or (source_evidence.get("pagination") or {}).get("stop_reason")
    )

    # Enforce explicit empty-state evidence guard for CONFIRMED_EMPTY
    effective_outcome: VerificationOutcome = verification.outcome
    effective_error: Optional[str] = verification.reason if verification.outcome == "INVALID" else None
    if effective_outcome == "CONFIRMED_EMPTY":
        empty_text = source_evidence.get("empty_text")
        has_empty_text = isinstance(empty_text, str) and bool(empty_text.strip())
        if not has_empty_text or len(verification.verified_jobs) > 0:
            effective_outcome = "INVALID"
            effective_error = "Missing explicit empty-state evidence or contradictory listings for CONFIRMED_EMPTY"

    crawl_status = {
        "COMPLETE": "completed",
        "CONFIRMED_EMPTY": "completed",
        "PARTIAL": "partial",
        "INVALID": "failed",
    }[effective_outcome]

    created_count = 0
    updated_count = 0
    unchanged_count = 0
    deactivated_count = 0
    promoted_version: Optional[int] = None
    previous_version: Optional[int] = None
    final_bp_version: Optional[int] = blueprint_version
    reconciled_jobs: list[dict[str, Any]] = []

    with db_connection(config) as conn:
        # Preserve global lock ordering: advisory lock -> company_leases -> crawl_runs -> blueprints -> jobs
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (company_id,))

        if lease_token is not None:
            lease = conn.execute(
                """SELECT run_id FROM company_leases
                   WHERE owner=%s AND expires_at > clock_timestamp() FOR UPDATE""",
                (lease_token,),
            ).fetchone()
            if not lease or lease["run_id"] != run_id:
                return ReconciliationResult(
                    run_id=run_id,
                    company_id=company_id,
                    outcome=effective_outcome,
                    applied=False,
                    deduplicated=False,
                    crawl_status="failed",
                    error_message="Crawl lease expired",
                )

        run_row = conn.execute(
            """SELECT id, company_id, blueprint_version, status, batch_number, checkpoint,
                      verification_status, discovered_count, created_count, updated_count,
                      unchanged_count, deactivated_count, reconciled_at, error_message
               FROM crawl_runs WHERE id=%s FOR UPDATE""",
            (run_id,),
        ).fetchone()

        # Idempotent once-per-run guard: replaying an already-reconciled run_id performs ZERO mutations
        if run_row is not None and run_row["reconciled_at"] is not None:
            if lease_token is not None:
                conn.execute("DELETE FROM company_leases WHERE owner=%s", (lease_token,))
            active_cnt = conn.execute(
                "SELECT count(*) AS cnt FROM jobs WHERE company_id=%s AND is_active=TRUE",
                (company_id,),
            ).fetchone()["cnt"]
            return ReconciliationResult(
                run_id=run_id,
                company_id=company_id,
                outcome=run_row["verification_status"] or effective_outcome,
                applied=False,
                deduplicated=True,
                created_count=int(run_row["created_count"] or 0),
                updated_count=int(run_row["updated_count"] or 0),
                unchanged_count=int(run_row["unchanged_count"] or 0),
                deactivated_count=int(run_row["deactivated_count"] or 0),
                active_job_count=int(active_cnt),
                blueprint_version=run_row["blueprint_version"],
                crawl_status=run_row["status"],
                error_message=run_row["error_message"],
            )

        if run_row is None:
            conn.execute(
                """INSERT INTO crawl_runs (
                       id, company_id, company_name, career_url, blueprint_version,
                       status, started_at
                   ) VALUES (%s, %s, %s, %s, %s, 'running', %s)""",
                (
                    run_id,
                    company_id,
                    json.dumps(company_list, ensure_ascii=False),
                    career_url,
                    blueprint_version,
                    ts,
                ),
            )
        else:
            if run_row["company_id"] != company_id:
                raise ValueError("crawl_run belongs to a different company")
            if expected_batch is not None and (
                run_row["status"] != "running"
                or run_row["batch_number"] != expected_batch
                or run_row["checkpoint"] != expected_checkpoint
            ):
                return ReconciliationResult(
                    run_id=run_id,
                    company_id=company_id,
                    outcome=effective_outcome,
                    applied=False,
                    deduplicated=True,
                    blueprint_version=run_row["blueprint_version"],
                    crawl_status=run_row["status"],
                )
            if final_bp_version is None:
                final_bp_version = run_row["blueprint_version"]

        # Stage final batch rows if supplied inside the same transaction
        if stage_jobs_for_run:
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO staged_jobs (run_id, canonical_url, payload)
                       VALUES (%s, %s, %s)
                       ON CONFLICT (run_id, canonical_url) DO UPDATE SET payload=excluded.payload""",
                    [(run_id, job["canonical_url"], Jsonb(job)) for job in stage_jobs_for_run],
                )

        # Candidate replacement promotion: promote ONLY after scope, paging & verification pass
        eff_verification = (
            VerificationResult(
                outcome="INVALID",
                reason=effective_error or verification.reason,
                reasons=[effective_error or verification.reason],
                verified_jobs=[],
                unique_count=0,
                stop_reason=effective_stop,
            )
            if effective_outcome == "INVALID" and verification.outcome != "INVALID"
            else verification
        )

        if candidate_version is not None:
            cand_row = conn.execute(
                "SELECT version, blueprint_json, status FROM blueprints WHERE company_id=%s AND version=%s",
                (company_id, candidate_version),
            ).fetchone()
            if cand_row is not None and cand_row["status"] == "candidate":
                ok_promo, _ = is_candidate_promotable(
                    cand_row["blueprint_json"],
                    website=career_url,
                    final_url=final_url,
                    permitted_hosts=permitted_hosts,
                    verification=eff_verification,
                    stop_reason=effective_stop,
                )
                if ok_promo:
                    prev_active = conn.execute(
                        "SELECT version FROM blueprints WHERE company_id=%s AND status='active'",
                        (company_id,),
                    ).fetchone()
                    previous_version = prev_active["version"] if prev_active else None
                    conn.execute(
                        "UPDATE blueprints SET status='inactive' WHERE company_id=%s AND status='active'",
                        (company_id,),
                    )
                    conn.execute(
                        "UPDATE blueprints SET status='active' WHERE company_id=%s AND version=%s",
                        (company_id, candidate_version),
                    )
                    promoted_version = candidate_version
                    final_bp_version = candidate_version
                else:
                    conn.execute(
                        "UPDATE blueprints SET status='failed' WHERE company_id=%s AND version=%s",
                        (company_id, candidate_version),
                    )
        elif candidate_blueprint is not None:
            ok_promo, _ = is_candidate_promotable(
                candidate_blueprint,
                website=career_url,
                final_url=final_url,
                permitted_hosts=permitted_hosts,
                verification=eff_verification,
                stop_reason=effective_stop,
            )
            if ok_promo:
                prev_active = conn.execute(
                    "SELECT version FROM blueprints WHERE company_id=%s AND status='active'",
                    (company_id,),
                ).fetchone()
                previous_version = prev_active["version"] if prev_active else None
                next_ver = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) + 1 AS v FROM blueprints WHERE company_id=%s",
                    (company_id,),
                ).fetchone()["v"]
                conn.execute(
                    "UPDATE blueprints SET status='inactive' WHERE company_id=%s AND status='active'",
                    (company_id,),
                )
                conn.execute(
                    """INSERT INTO blueprints (company_id, version, blueprint_json, status)
                       VALUES (%s, %s, %s, 'active')""",
                    (company_id, next_ver, Jsonb(candidate_blueprint)),
                )
                promoted_version = int(next_ver)
                final_bp_version = int(next_ver)

        # Reconcile Jobs table according to verification outcome
        if effective_outcome in ("COMPLETE", "PARTIAL"):
            existing_rows = conn.execute(
                "SELECT * FROM jobs WHERE company_id=%s ORDER BY id FOR UPDATE",
                (company_id,),
            ).fetchall()
            by_url_key: dict[str, dict[str, Any]] = {}
            used_unique_keys: set[str] = set()
            for row in existing_rows:
                used_unique_keys.add(row["unique_key"])
                url_key = normalize_url_key(row["canonical_url"]) or row["canonical_url"]
                by_url_key.setdefault(url_key, row)

            matched_ids: set[int] = set()
            for job in verification.verified_jobs:
                clean_url = clean_url_for_storage(job["canonical_url"])
                url_key = normalize_url_key(clean_url) or clean_url
                title = " ".join(str(job["title"]).split())
                source_job_id = str(job["source_job_id"]) if job.get("source_job_id") is not None else None
                locations = _locations(job)
                location = " | ".join(locations)[:300] or None
                qualifications = job.get("qualifications")
                department = job.get("department")
                employment_type = job.get("employment_type")
                description_snippet = job.get("description_snippet")
                details = job.get("details") if isinstance(job.get("details"), dict) else {}
                details_json = json.dumps(details, sort_keys=True, ensure_ascii=False)
                posted_unix = to_unix_timestamp(job.get("posted_at"))
                content_hash = _compute_job_content_hash(
                    {
                        "title": title,
                        "canonical_url": clean_url,
                        "source_job_id": source_job_id,
                        "location": location,
                        "locations": locations,
                        "qualifications": qualifications,
                        "department": department,
                        "employment_type": employment_type,
                        "description_snippet": description_snippet,
                        "details": details,
                        "posted_at": posted_unix,
                    }
                )

                existing = by_url_key.get(url_key)
                if existing is None:
                    ukey = normalize_unique_key(url_key)
                    if ukey in used_unique_keys:
                        ukey = normalize_unique_key(f"url:{compute_content_hash(url_key)}")
                    used_unique_keys.add(ukey)
                    inserted = conn.execute(
                        """INSERT INTO jobs (
                               company_id, company_name, target_job, unique_key, source_job_id,
                               canonical_url, title, location, locations, qualifications, department, employment_type,
                               description_snippet, details_json, content_hash, extraction_method,
                               is_active, posted_at, first_seen_at, last_seen_at,
                               content_updated_at, last_crawl_run_id
                           ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,TRUE,%s,%s,%s,%s,%s)
                           RETURNING *""",
                        (
                            company_id,
                            json.dumps(company_list, ensure_ascii=False),
                            json.dumps(target_list, ensure_ascii=False),
                            ukey,
                            source_job_id,
                            clean_url,
                            title,
                            location, locations, qualifications,
                            department,
                            employment_type,
                            description_snippet,
                            details_json,
                            content_hash,
                            method,
                            posted_unix,
                            ts,
                            ts,
                            ts,
                            run_id,
                        ),
                    ).fetchone()
                    matched_ids.add(inserted["id"])
                    by_url_key[url_key] = inserted
                    created_count += 1
                    reconciled_jobs.append(_deserialize_job_row(inserted))
                else:
                    matched_ids.add(existing["id"])
                    merged_companies = normalize_string_list(
                        [*normalize_string_list(existing["company_name"]), *company_list]
                    )
                    merged_targets = normalize_string_list(
                        [*normalize_string_list(existing["target_job"]), *target_list]
                    )
                    content_changed = any(
                        [
                            existing["title"] != title,
                            existing["location"] != location,
                            _locations(existing) != locations,
                            existing["qualifications"] != qualifications,
                            existing["department"] != department,
                            existing["employment_type"] != employment_type,
                            existing["description_snippet"] != description_snippet,
                            existing["details_json"] != details_json,
                            existing["posted_at"] != posted_unix,
                            existing["canonical_url"] != clean_url,
                        ]
                    )
                    reactivated = not bool(existing["is_active"])
                    if content_changed or reactivated:
                        next_updated_at = ts if content_changed else existing["content_updated_at"]
                        updated = conn.execute(
                            """UPDATE jobs
                               SET company_name = %s,
                                   target_job = %s,
                                   source_job_id = COALESCE(%s, source_job_id),
                                   canonical_url = %s,
                                   title = %s,
                                   location = %s, locations = %s, qualifications = %s,
                                   department = %s,
                                   employment_type = %s,
                                   description_snippet = %s,
                                   details_json = %s,
                                   content_hash = %s,
                                   extraction_method = %s,
                                   is_active = TRUE,
                                   posted_at = %s,
                                   last_seen_at = %s,
                                   content_updated_at = %s,
                                   last_crawl_run_id = %s
                               WHERE id = %s
                               RETURNING *""",
                            (
                                json.dumps(merged_companies, ensure_ascii=False),
                                json.dumps(merged_targets, ensure_ascii=False),
                                source_job_id,
                                clean_url,
                                title,
                                location, locations, qualifications,
                                department,
                                employment_type,
                                description_snippet,
                                details_json,
                                content_hash,
                                method,
                                posted_unix,
                                ts,
                                next_updated_at,
                                run_id,
                                existing["id"],
                            ),
                        ).fetchone()
                        updated_count += 1
                        reconciled_jobs.append(_deserialize_job_row(updated))
                    else:
                        touched = conn.execute(
                            """UPDATE jobs
                               SET company_name = %s,
                                   target_job = %s,
                                   last_seen_at = %s,
                                   last_crawl_run_id = %s
                               WHERE id = %s
                               RETURNING *""",
                            (
                                json.dumps(merged_companies, ensure_ascii=False),
                                json.dumps(merged_targets, ensure_ascii=False),
                                ts,
                                run_id,
                                existing["id"],
                            ),
                        ).fetchone()
                        unchanged_count += 1
                        reconciled_jobs.append(_deserialize_job_row(touched))

            # ONLY COMPLETE authorizes deactivating missing jobs
            if effective_outcome == "COMPLETE":
                missing_active_ids = [
                    row["id"]
                    for row in existing_rows
                    if bool(row["is_active"]) and row["id"] not in matched_ids
                ]
                if missing_active_ids:
                    deact = conn.execute(
                        """UPDATE jobs
                           SET is_active = FALSE,
                               last_crawl_run_id = %s
                           WHERE company_id = %s AND is_active = TRUE AND id = ANY(%s)""",
                        (run_id, company_id, missing_active_ids),
                    )
                    deactivated_count = int(deact.rowcount or 0)

        active_job_count = int(
            conn.execute(
                "SELECT count(*) AS cnt FROM jobs WHERE company_id=%s AND is_active=TRUE",
                (company_id,),
            ).fetchone()["cnt"]
        )

        next_batch = (expected_batch + 1) if expected_batch is not None else None
        # Finalize crawl_runs and stamp reconciled_at in the SAME transaction
        conn.execute(
            """UPDATE crawl_runs
               SET blueprint_version = COALESCE(%s, blueprint_version),
                   batch_number = COALESCE(%s, batch_number),
                   checkpoint = NULL,
                   verification_status = %s,
                   status = %s,
                   discovered_count = %s,
                   created_count = %s,
                   updated_count = %s,
                   unchanged_count = %s,
                   deactivated_count = %s,
                   error_message = %s,
                   finished_at = COALESCE(finished_at, %s),
                   reconciled_at = %s
               WHERE id = %s""",
            (
                final_bp_version,
                next_batch,
                effective_outcome,
                crawl_status,
                len(verification.verified_jobs),
                created_count,
                updated_count,
                unchanged_count,
                deactivated_count,
                effective_error,
                ts,
                ts,
                run_id,
            ),
        )

        if sub_repo is not None:
            conn.execute("INSERT INTO pending_site_metadata (run_id) VALUES (%s)", (run_id,))

        if lease_token is not None:
            released = conn.execute(
                "DELETE FROM company_leases WHERE owner=%s AND expires_at > clock_timestamp()",
                (lease_token,),
            )
            if not released.rowcount:
                conn.rollback()
                return ReconciliationResult(
                    run_id=run_id,
                    company_id=company_id,
                    outcome=effective_outcome,
                    applied=False,
                    deduplicated=False,
                    crawl_status="failed",
                    error_message="Crawl lease expired",
                )

    # Update Career Site metadata ONLY after the atomic Jobs DB reconciliation succeeds once
    if sub_repo is not None:
        deliver_site_metadata(config, sub_repo, company_id)

    return ReconciliationResult(
        run_id=run_id,
        company_id=company_id,
        outcome=effective_outcome,
        applied=True,
        deduplicated=False,
        created_count=created_count,
        updated_count=updated_count,
        unchanged_count=unchanged_count,
        deactivated_count=deactivated_count,
        active_job_count=active_job_count,
        promoted_blueprint_version=promoted_version,
        previous_blueprint_version=previous_version,
        blueprint_version=final_bp_version,
        crawl_status=crawl_status,
        jobs=reconciled_jobs,
        error_message=effective_error,
    )
