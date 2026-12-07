"""Crawler orchestration service (V2 Step 1)."""

from __future__ import annotations

from typing import Optional

from databases.jobs.repository import JobRepository, utc_now_unix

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
from .utils import slugify_company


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
    ) -> None:
        self.repository = repository
        self.fetcher = fetcher or CareerSiteFetcher()
        self.deterministic_extractor = deterministic_extractor or DeterministicExtractor()
        self.llm_extractor = llm_extractor or LLMFallbackExtractor()

    def crawl_company(self, request: CrawlRequest) -> CrawlResponse:
        company_id = request.company_id or slugify_company(request.company_name[0], request.website)
        run_id = self.repository.start_crawl_run(
            company_id=company_id,
            company_name=request.company_name,
            career_url=request.website,
        )

        try:
            discovery = self.fetcher.discover(request.website, max_jobs=request.max_jobs)
        except Exception as exc:
            error_msg = f"Failed to fetch career site {request.website}: {exc}"
            # Failed crawl MUST NOT deactivate existing active jobs.
            self.repository.finish_crawl_run(
                run_id=run_id,
                status="failed",
                error_message=error_msg,
            )
            return CrawlResponse(
                crawl_run_id=run_id,
                status="failed",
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
        seen_unique_keys: set[str] = set()
        persisted_jobs: list[JobRecord] = []
        total_candidates = len(discovery.candidates)

        print(
            f"=== CRAWL START | company_name={request.company_name} ({company_id}) | "
            f"target_job={request.target_job} | strategy={discovery.strategy_used} | "
            f"discovered={total_candidates} | run={run_id} ===",
            flush=True,
        )

        with self.repository.session():
            for idx, candidate in enumerate(discovery.candidates, start=1):
                seen_unique_keys.add(candidate.unique_key)
                existing = self.repository.get_job_by_unique_key(company_id, candidate.unique_key)

                # Skip repeated extraction when fetched content is unchanged.
                if existing is not None and existing["content_hash"] == candidate.content_hash:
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
            is_complete = discovery.is_complete and extraction_failed_count == 0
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
    for prefix in ("greenhouse", "lever", "ashby", "smartrecruiters"):
        if unique_key.startswith(f"{prefix}:"):
            return prefix
    if unique_key.startswith("jsonld:"):
        return "json_ld"
    return "generic_json"
