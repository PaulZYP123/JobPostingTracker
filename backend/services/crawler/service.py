"""Crawler orchestration service (V2 Step 1)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Optional
from uuid import uuid4

from databases.jobs.repository import JobRepository, normalize_unique_key, utc_now_unix
from databases.jobs.workflow import CrawlWorkflow
from databases.subscriptions.repository import SubscriptionRepository
from services.site_access import SiteAccessError, SiteClient, UnsafeDestination

from .blueprints import Blueprint
from .pagination import (
    PaginationCheckpointStore,
    build_default_checkpoint_store,
    run_paginated_batch,
)
from .verification import verify_crawl
from .extractors import (
    CareerSiteFetcher,
    DeterministicExtractor,
    ExtractionError,
    LLMFallbackExtractor,
    RawJobCandidate,
)
from .models import (
    CrawlRequest,
    CrawlResponse,
    JobRecord,
    RetryExtractionsRequest,
    RetryExtractionsResponse,
)
from .utils import compute_content_hash, slugify_company
from .workday import normalize_posting_url


def _match_scheduled_urls(
    candidates: list[RawJobCandidate], stored: dict[str, str]
) -> tuple[list[RawJobCandidate], set[str]]:
    """Resolve the full set of observed URLs to storage keys before extraction."""
    by_url = {normalize_posting_url(c.canonical_url): c for c in candidates}
    known: dict[str, str] = {}
    known_keys: set[str] = set()
    reserved = set(stored)
    for key, url in stored.items():
        url = normalize_posting_url(url)
        if url in by_url:
            known_keys.add(key)
            known[url] = key

    for url, candidate in by_url.items():
        if url in known:
            by_url[url] = replace(candidate, unique_key=known[url])
            continue
        key = normalize_unique_key(candidate.unique_key)
        if key in reserved:
            # Provider IDs may be reused even while the original posting is active.
            key = f"{candidate.parser_hint}:url:{compute_content_hash(url)}"
            by_url[url] = replace(candidate, unique_key=key)
        reserved.add(key)
    return list(by_url.values()), known_keys


def format_job_line(index: int, total: int, action: str, record: dict) -> str:
    """Format a single structured job record as a readable one-line terminal entry."""
    return (
        f"[{index}/{total}] [{action.upper()}] "
        f"company_name={record.get('company_name')} | "
        f"target_job={record.get('target_job')} | "
        f"title={record.get('title')!r} | "
        f"location={record.get('location') or 'N/A'} | "
        f"department={record.get('department') or 'N/A'} | "
        f"posted_at={record.get('posted_at') or 'N/A'} | "
        f"url={record.get('canonical_url')}"
    )


class CrawlerService:
    """Coordinates crawling, snapshot preservation, extraction, deduplication, and deactivation."""

    def __init__(
        self,
        repository: JobRepository,
        fetcher: Optional[CareerSiteFetcher] = None,
        deterministic_extractor: Optional[DeterministicExtractor] = None,
        llm_extractor: Optional[LLMFallbackExtractor] = None,
        sub_repo: Optional[SubscriptionRepository] = None,
        checkpoint_store: Optional[PaginationCheckpointStore] = None,
        dispatcher: Optional[Any] = None,
        batch_page_limit: int = 10,
        discover_pagination: Optional[bool] = None,
    ) -> None:
        self.repository = repository
        self.sub_repo = sub_repo
        self.checkpoint_store: PaginationCheckpointStore = checkpoint_store or build_default_checkpoint_store()
        self.dispatcher = dispatcher
        self.batch_page_limit = max(1, int(batch_page_limit))
        self.discover_pagination = (
            bool(discover_pagination)
            if discover_pagination is not None
            else (sub_repo is not None or checkpoint_store is not None or dispatcher is not None)
        )
        self.fetcher = fetcher or CareerSiteFetcher()
        self.scheduled_fetcher = fetcher or CareerSiteFetcher(ats_only=True)
        self.deterministic_extractor = deterministic_extractor or DeterministicExtractor()
        self.llm_extractor = llm_extractor or LLMFallbackExtractor()

    def _execute_saved(self, request: CrawlRequest, company_id: str, workflow: CrawlWorkflow, saved):
        batch = request.batch_number
        run_id = request.run_id or str(uuid4())
        expected = request.expected_checkpoint if batch > 0 else None
        version = saved["version"] if saved else request.blueprint_version
        summary = dict(crawl_run_id=run_id, company_id=company_id, company_name=request.company_name,
                       target_job=request.target_job, career_url=request.website, discovered_count=0,
                       created_count=0, updated_count=0, unchanged_count=0, deactivated_count=0,
                       extraction_failed_count=0, strategy_used="blueprint",
                       blueprint_version=version, batch_number=batch)
        if saved is None or (batch == 0 and saved["status"] != "active"):
            return CrawlResponse(**summary, status="failed", error_message="Blueprint requires repair")

        token = workflow.claim(
            company_id, run_id, version, ttl=900, batch=batch, expected=expected,
            company_name=request.company_name[0], career_url=request.website,
        )
        if token is None:
            if batch > 0:
                run = workflow.get_run(run_id)
                if (run and run["company_id"] == company_id and run["blueprint_version"] == version
                        and (run["batch_number"] > batch or run["status"] != "running")):
                    return CrawlResponse(
                        **summary,
                        status="partial" if run["status"] != "running" else "running",
                        deduplicated=True,
                    )
            return CrawlResponse(**summary, status="failed", error_message="Crawl lease unavailable")

        effective_limit = request.batch_page_limit or self.batch_page_limit
        redis_state = self.checkpoint_store.load(run_id) if batch > 0 else None
        prior_staged = workflow.get_staged_jobs(run_id) if batch > 0 else None
        try:
            rule = Blueprint.model_validate(saved["blueprint_json"])
            with SiteClient() as client:
                batch_res = run_paginated_batch(
                    rule=rule,
                    website=request.website,
                    client=client,
                    run_id=run_id,
                    company_id=company_id,
                    blueprint_version=version,
                    batch_number=batch,
                    expected_checkpoint=expected,
                    redis_checkpoint=redis_state,
                    prior_staged_jobs=prior_staged,
                    batch_page_limit=effective_limit,
                    discover_pagination=self.discover_pagination,
                )
            batch_res.source_evidence["version"] = version
            raw_batch_count = len(batch_res.batch_jobs)
            if request.max_jobs:
                batch_res.batch_jobs = batch_res.batch_jobs[:request.max_jobs]
            capped = bool(request.max_jobs and raw_batch_count > request.max_jobs)
        except Exception as exc:
            access = isinstance(exc, SiteAccessError)
            error = str(exc) or type(exc).__name__
            committed = workflow.advance(token, batch, expected, [], staged_only=True, error=error,
                                         invalid_rule=not access or isinstance(exc, UnsafeDestination))
            self.checkpoint_store.delete(run_id)
            if access and committed:
                (self.sub_repo or SubscriptionRepository()).record_access_failure(company_id)
            return CrawlResponse(**summary, status="failed", error_message=error, needs_human_review=access)

        if batch_res.stop_reason == "batch_limit_reached" and batch_res.next_request is not None:
            if batch_res.checkpoint_payload is not None:
                self.checkpoint_store.save(run_id, batch_res.checkpoint_payload)
            if not workflow.advance(token, batch, expected, batch_res.batch_jobs,
                                    next_request=batch_res.next_request):
                return CrawlResponse(**summary, status="failed", error_message="Crawl lease expired")
            continuation_queued = False
            enqueue_error: Optional[str] = None
            if self.dispatcher is not None:
                cont_task_key = f"crawl:{company_id}:{run_id}:b{batch + 1}"
                cont_payload = {
                    "task_key": cont_task_key,
                    "task_type": "continuation",
                    "company_id": company_id,
                    "company_name": request.company_name,
                    "website": request.website,
                    "target_job": request.target_job,
                    "max_jobs": request.max_jobs,
                    "run_id": run_id,
                    "blueprint_version": version,
                    "batch_number": batch + 1,
                    "expected_checkpoint": batch_res.next_request,
                    "batch_page_limit": effective_limit,
                }
                try:
                    self.dispatcher.enqueue("crawl", task_key=cont_task_key, payload=cont_payload)
                    workflow.mark_work_submitted(run_id, batch + 1)
                    continuation_queued = True
                except Exception as exc:
                    enqueue_error = f"Continuation enqueue failed: {exc}"
            summary["discovered_count"] = len(batch_res.batch_jobs)
            return CrawlResponse(
                **summary,
                status="running",
                staged_jobs=batch_res.batch_jobs,
                source_evidence=batch_res.source_evidence,
                reported_total=batch_res.reported_total,
                paging_controls=batch_res.paging_controls,
                pages_fetched=batch_res.pages_fetched,
                stop_reason=batch_res.stop_reason,
                continuation_queued=continuation_queued,
                next_request=batch_res.next_request,
                error_message=enqueue_error,
            )

        combined_for_verify = (list(prior_staged or []) + list(batch_res.batch_jobs)) if batch > 0 else list(batch_res.batch_jobs)
        previous_count: Optional[int] = None
        if self.sub_repo is not None:
            site_row = self.sub_repo.get_company(company_id)
            if site_row is not None:
                previous_count = site_row.get("last_successful_job_count")
        verification = verify_crawl(
            combined_for_verify,
            allowed_hosts=rule.allowed_hosts,
            source_evidence=batch_res.source_evidence,
            reported_total=batch_res.reported_total,
            paging_controls=batch_res.paging_controls,
            stop_reason=batch_res.stop_reason,
            previous_job_count=previous_count,
            capped=capped,
        )
        batch_res.source_evidence["verification"] = {
            "outcome": verification.outcome,
            "reason": verification.reason,
            "reasons": verification.reasons,
            "unique_count": verification.unique_count,
            "duplicates_removed": verification.duplicates_removed,
        }
        run_error = batch_res.error_message or (
            verification.reason if verification.outcome == "INVALID" else None
        )
        if not workflow.advance(token, batch, expected, batch_res.batch_jobs,
                                outcome=verification.outcome, error=run_error):
            return CrawlResponse(**summary, status="failed", error_message="Crawl lease expired")
        self.checkpoint_store.delete(run_id)
        if batch_res.needs_human_review:
            (self.sub_repo or SubscriptionRepository()).flag_human_review(company_id, crawl_status="partial")
        all_staged = workflow.get_staged_jobs(run_id) if batch > 0 else batch_res.batch_jobs
        if request.max_jobs:
            all_staged = all_staged[:request.max_jobs]
        summary["discovered_count"] = len(all_staged)
        return CrawlResponse(
            **summary,
            status="partial",
            staged_jobs=all_staged,
            source_evidence=batch_res.source_evidence,
            reported_total=batch_res.reported_total,
            paging_controls=batch_res.paging_controls,
            pages_fetched=batch_res.total_pages_fetched,
            stop_reason=batch_res.stop_reason,
            verification_outcome=verification.outcome,
            verification_reason=verification.reason,
            verification_reasons=verification.reasons,
            needs_human_review=batch_res.needs_human_review,
            error_message=run_error,
        )

    def crawl_company(self, request: CrawlRequest, *, scheduled: bool = False) -> CrawlResponse:
        company_id = request.company_id or slugify_company(request.company_name[0], request.website)
        if self.repository.config.is_postgres:
            workflow = CrawlWorkflow(self.repository.config)
            if request.batch_number > 0:
                saved = (
                    workflow.get_blueprint(company_id, request.blueprint_version)
                    if request.blueprint_version is not None
                    else None
                )
                return self._execute_saved(request, company_id, workflow, saved)
            saved = workflow.current_rule(company_id)
            if saved:
                return self._execute_saved(request, company_id, workflow, saved)
        run_id = self.repository.start_crawl_run(
            company_id=company_id,
            company_name=request.company_name,
            career_url=request.website,
        )

        try:
            fetcher = self.scheduled_fetcher if scheduled else self.fetcher
            discovery = fetcher.discover(request.website, max_jobs=request.max_jobs)
            if scheduled and not discovery.strategy_used.startswith("structured_api:"):
                discovery = replace(discovery, candidates=[], is_complete=False)
        except Exception as exc:
            error_msg = f"Failed to fetch career site: {exc}"
            # Failed crawl MUST NOT deactivate existing active jobs.
            self.repository.finish_crawl_run(
                run_id=run_id,
                status="failed",
                error_message=error_msg,
            )
            if isinstance(exc, SiteAccessError):
                sites = self.sub_repo or SubscriptionRepository()
                sites.record_access_failure(company_id)
            return CrawlResponse(
                crawl_run_id=run_id,
                status="failed",
                needs_human_review=isinstance(exc, SiteAccessError),
                company_id=company_id,
                company_name=request.company_name,
                target_job=request.target_job,
                career_url=request.website,
                discovered_count=0,
                created_count=0,
                updated_count=0,
                unchanged_count=0,
                deactivated_count=0,
                extraction_failed_count=0,
                error_message=error_msg,
                jobs=[],
            )

        created_count = 0
        updated_count = 0
        unchanged_count = 0
        extraction_failed_count = 0
        persisted_jobs: list[JobRecord] = []
        candidates = discovery.candidates

        with self.repository.session():
            known_keys: set[str] = set()
            if scheduled:
                candidates, known_keys = _match_scheduled_urls(
                    candidates, self.repository.job_urls_by_key(company_id)
                )
            seen_unique_keys = known_keys | {c.unique_key for c in candidates}
            total_candidates = len(candidates)
            print(
                f"=== CRAWL START | company_name={request.company_name} ({company_id}) | "
                f"target_job={request.target_job} | strategy={discovery.strategy_used} | "
                f"discovered={total_candidates} | run={run_id} ===",
                flush=True,
            )

            for idx, candidate in enumerate(candidates, start=1):
                if scheduled:
                    skip = candidate.unique_key in known_keys
                else:
                    existing = self.repository.get_job_by_unique_key(company_id, candidate.unique_key)
                    skip = existing is not None and existing["content_hash"] == candidate.content_hash

                if skip:
                    self.repository.touch_unchanged_job(
                        company_id=company_id,
                        unique_key=candidate.unique_key,
                        crawl_run_id=run_id,
                        company_name=request.company_name,
                        target_job=request.target_job or None,
                    )
                    unchanged_count += 1
                    refreshed = self.repository.get_job_by_unique_key(company_id, candidate.unique_key)
                    if refreshed:
                        print(format_job_line(idx, total_candidates, "unchanged", refreshed), flush=True)
                        persisted_jobs.append(JobRecord(**refreshed))
                    continue

                # Preserve fetched raw content BEFORE extraction so failed extractions can be retried
                # without downloading again.
                self.repository.upsert_raw_snapshot(
                    company_id=company_id,
                    company_name=request.company_name,
                    unique_key=candidate.unique_key,
                    source_job_id=candidate.source_job_id,
                    canonical_url=candidate.canonical_url,
                    content_type=candidate.content_type,
                    content_hash=candidate.content_hash,
                    raw_content=candidate.raw_content,
                    extraction_status="pending",
                    crawl_run_id=run_id,
                )

                try:
                    extracted, method = self._extract_candidate(candidate, use_llm=request.use_llm)
                except Exception as exc:
                    extraction_failed_count += 1
                    print(
                        f"[{idx}/{total_candidates}] [EXTRACTION_FAILED] "
                        f"url={candidate.canonical_url} | error={exc}",
                        flush=True,
                    )
                    self.repository.upsert_raw_snapshot(
                        company_id=company_id,
                        company_name=request.company_name,
                        unique_key=candidate.unique_key,
                        source_job_id=candidate.source_job_id,
                        canonical_url=candidate.canonical_url,
                        content_type=candidate.content_type,
                        content_hash=candidate.content_hash,
                        raw_content=candidate.raw_content,
                        extraction_status="failed",
                        extraction_error=str(exc),
                        crawl_run_id=run_id,
                    )
                    continue

                self.repository.upsert_raw_snapshot(
                    company_id=company_id,
                    company_name=request.company_name,
                    unique_key=candidate.unique_key,
                    source_job_id=extracted.source_job_id or candidate.source_job_id,
                    canonical_url=extracted.canonical_url,
                    content_type=candidate.content_type,
                    content_hash=candidate.content_hash,
                    raw_content=candidate.raw_content,
                    extraction_status="succeeded",
                    extraction_method=method,
                    extraction_error=None,
                    crawl_run_id=run_id,
                )

                action, record = self.repository.upsert_job(
                    company_id=company_id,
                    company_name=request.company_name,
                    target_job=request.target_job,
                    unique_key=candidate.unique_key,
                    source_job_id=extracted.source_job_id or candidate.source_job_id,
                    canonical_url=extracted.canonical_url,
                    title=extracted.title,
                    location=extracted.location,
                    department=extracted.department,
                    employment_type=extracted.employment_type,
                    description_snippet=extracted.description_snippet,
                    details=extracted.details,
                    content_hash=candidate.content_hash,
                    extraction_method=method,
                    posted_at=extracted.posted_at,
                    crawl_run_id=run_id,
                )
                print(format_job_line(idx, total_candidates, action, record), flush=True)
                if action == "created":
                    created_count += 1
                elif action == "updated":
                    updated_count += 1
                else:
                    unchanged_count += 1
                persisted_jobs.append(JobRecord(**record))

            # Only mark missing jobs inactive after a successful, complete crawl.
            is_complete = discovery.is_complete and request.max_jobs is None and extraction_failed_count == 0
            if is_complete:
                deactivated_count = self.repository.mark_missing_jobs_inactive(
                    company_id=company_id,
                    seen_unique_keys=seen_unique_keys,
                    crawl_run_id=run_id,
                )
                run_status = "completed"
            else:
                deactivated_count = 0
                run_status = "partial"

            warning_text = "; ".join(discovery.warnings) if discovery.warnings else None
            self.repository.finish_crawl_run(
                run_id=run_id,
                status=run_status,
                strategy_used=discovery.strategy_used,
                discovered_count=total_candidates,
                created_count=created_count,
                updated_count=updated_count,
                unchanged_count=unchanged_count,
                deactivated_count=deactivated_count,
                extraction_failed_count=extraction_failed_count,
                error_message=warning_text,
            )

        print(
            f"=== CRAWL END | company_name={request.company_name} | status={run_status} | "
            f"discovered={total_candidates} created={created_count} updated={updated_count} "
            f"unchanged={unchanged_count} deactivated={deactivated_count} failed={extraction_failed_count} ===",
            flush=True,
        )

        return CrawlResponse(
            crawl_run_id=run_id,
            status=run_status,
            company_id=company_id,
            company_name=request.company_name,
            target_job=request.target_job,
            career_url=request.website,
            strategy_used=discovery.strategy_used,
            discovered_count=total_candidates,
            created_count=created_count,
            updated_count=updated_count,
            unchanged_count=unchanged_count,
            deactivated_count=deactivated_count,
            extraction_failed_count=extraction_failed_count,
            error_message=warning_text,
            jobs=persisted_jobs,
        )

    def retry_failed_extractions(
        self, request: RetryExtractionsRequest
    ) -> RetryExtractionsResponse:
        """Retry failed extractions using preserved raw snapshots without re-downloading."""
        snapshots = self.repository.list_failed_snapshots(
            company_id=request.company_id,
            limit=request.limit,
        )
        succeeded = 0
        still_failed = 0
        errors: list[str] = []

        for snap in snapshots:
            hint = _infer_parser_hint(snap["unique_key"], snap["content_type"])
            candidate = RawJobCandidate(
                unique_key=snap["unique_key"],
                canonical_url=snap["canonical_url"],
                content_type=snap["content_type"],
                raw_content=snap["raw_content"],
                content_hash=snap["content_hash"],
                source_job_id=snap.get("source_job_id"),
                parser_hint=hint,
            )
            try:
                extracted, method = self._extract_candidate(candidate, use_llm=request.use_llm)
                self.repository.upsert_job(
                    company_id=snap["company_id"],
                    company_name=snap["company_name"],
                    unique_key=snap["unique_key"],
                    source_job_id=extracted.source_job_id or snap.get("source_job_id"),
                    canonical_url=extracted.canonical_url,
                    title=extracted.title,
                    location=extracted.location,
                    department=extracted.department,
                    employment_type=extracted.employment_type,
                    description_snippet=extracted.description_snippet,
                    details=extracted.details,
                    content_hash=snap["content_hash"],
                    extraction_method=method,
                    posted_at=extracted.posted_at,
                    crawl_run_id=snap.get("last_crawl_run_id"),
                    observed_at=utc_now_unix(),
                )
                self.repository.update_snapshot_extraction(
                    snapshot_id=snap["id"],
                    extraction_status="succeeded",
                    extraction_method=method,
                    extraction_error=None,
                )
                succeeded += 1
            except Exception as exc:
                still_failed += 1
                errors.append(f"{snap['canonical_url']}: {exc}")
                self.repository.update_snapshot_extraction(
                    snapshot_id=snap["id"],
                    extraction_status="failed",
                    extraction_error=str(exc),
                )

        return RetryExtractionsResponse(
            attempted=len(snapshots),
            succeeded=succeeded,
            still_failed=still_failed,
            errors=errors,
        )

    def _extract_candidate(self, candidate: RawJobCandidate, *, use_llm: bool):
        try:
            return self.deterministic_extractor.extract(candidate)
        except Exception as det_exc:
            if use_llm or self.llm_extractor.is_configured():
                if use_llm:
                    return self.llm_extractor.extract(candidate)
            raise ExtractionError(str(det_exc)) from det_exc


def _infer_parser_hint(unique_key: str, content_type: str) -> str:
    if content_type == "html":
        return "generic_html"
    for prefix in ("greenhouse", "lever", "ashby", "smartrecruiters", "workday"):
        if unique_key.startswith(f"{prefix}:"):
            return prefix
    if unique_key.startswith("jsonld:"):
        return "json_ld"
    return "generic_json"
