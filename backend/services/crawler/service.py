"""Crawler orchestration service (V2 Step 1)."""

from __future__ import annotations

from dataclasses import replace
import os
from typing import Any, Optional
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx

from databases.jobs.repository import JobRepository, normalize_unique_key, utc_now_unix
from databases.jobs.workflow import CrawlWorkflow
from databases.subscriptions.repository import SubscriptionRepository
from services.site_access import SiteAccessError, SiteClient, UnsafeDestination, validate_url

from .blueprint_discovery import MAX_DISCOVERY_ATTEMPTS, discover_or_repair_blueprint
from .blueprints import Blueprint, validate_source_scope
from .reconciliation import deliver_all_pending_site_metadata, deliver_site_metadata, reconcile_crawl_run
from .rendering import BrowserRequiredError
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
        blueprint_generator: Optional[Any] = None,
        auto_discover_blueprints: Optional[bool] = None,
        auto_reconcile: Optional[bool] = None,
        allow_browser: Optional[bool] = None,
        browser_queue_enabled: Optional[bool] = None,
    ) -> None:
        self.repository = repository
        self.sub_repo = sub_repo
        self.checkpoint_store: PaginationCheckpointStore = checkpoint_store or build_default_checkpoint_store()
        self.dispatcher = dispatcher
        self.batch_page_limit = max(1, int(batch_page_limit))
        if allow_browser is not None:
            self.allow_browser = bool(allow_browser)
        else:
            raw_browser = os.getenv("CRAWLER_ALLOW_BROWSER", "true").strip().lower()
            self.allow_browser = raw_browser not in ("0", "false", "no", "off")
        if browser_queue_enabled is not None:
            self.browser_queue_enabled = bool(browser_queue_enabled)
        else:
            disp_cfg = getattr(dispatcher, "config", None)
            cfg_queue = getattr(disp_cfg, "browser_crawl_queue", None)
            has_cfg_queue = isinstance(cfg_queue, str) and bool(cfg_queue.strip())
            mem_queues = getattr(dispatcher, "_queues", None)
            has_mem_queue = isinstance(mem_queues, dict) and "crawl_browser" in mem_queues
            self.browser_queue_enabled = bool(
                has_cfg_queue or has_mem_queue or os.getenv("CLOUD_TASKS_CRAWL_BROWSER_QUEUE", "").strip()
            )
        self.discover_pagination = (
            bool(discover_pagination)
            if discover_pagination is not None
            else (sub_repo is not None or checkpoint_store is not None or dispatcher is not None)
        )
        self.blueprint_generator = blueprint_generator
        self.discovery_configured = auto_discover_blueprints is not None or "CRAWLER_AUTO_DISCOVER_BLUEPRINTS" in os.environ
        if auto_discover_blueprints is not None:
            self.auto_discover_blueprints = bool(auto_discover_blueprints)
        else:
            env_flag = os.getenv("CRAWLER_AUTO_DISCOVER_BLUEPRINTS", "").strip().lower()
            self.auto_discover_blueprints = (
                blueprint_generator is not None or env_flag in ("1", "true", "yes", "on")
            )
        if auto_reconcile is not None:
            self.auto_reconcile = bool(auto_reconcile)
        else:
            rec_flag = os.getenv("CRAWLER_AUTO_RECONCILE", "").strip().lower()
            self.auto_reconcile = rec_flag in ("1", "true", "yes", "on")
        self.fetcher = fetcher or CareerSiteFetcher()
        self.scheduled_fetcher = fetcher or CareerSiteFetcher(ats_only=True)
        self.deterministic_extractor = deterministic_extractor or DeterministicExtractor()
        self.llm_extractor = llm_extractor or LLMFallbackExtractor()

    def _continuation_settings(self, request: CrawlRequest, limit: int) -> dict[str, Any]:
        return {
            "company_name": request.company_name,
            "target_job": request.target_job,
            "max_jobs": request.max_jobs,
            "partial_retry": request.partial_retry,
            "batch_page_limit": limit,
            "reconcile": request.reconcile,
            "discover_blueprint": request.discover_blueprint,
        }

    def recover_pending_work(self, *, limit: int = 50) -> dict[str, Any]:
        """Retry durable unsent continuations/browser handoffs and drain pending site metadata."""
        result: dict[str, Any] = {
            "company_ids": set(),
            "continuations_recovered": 0,
            "continuations_failed": 0,
            "site_metadata_drained": 0,
        }
        if not self.repository.config.is_postgres:
            return result
        if self.sub_repo is not None:
            result["site_metadata_drained"] = deliver_all_pending_site_metadata(
                self.repository.config, self.sub_repo, limit=limit
            )
        if self.dispatcher is None:
            return result
        workflow = CrawlWorkflow(self.repository.config)
        pending = workflow.list_unsent_work(limit=limit)
        for row in pending:
            checkpoint = row["request"] or {}
            target_queue = checkpoint.get("target_queue") or "crawl"
            if target_queue == "crawl_browser" and not self.browser_queue_enabled:
                target_queue = "crawl"
            options = checkpoint.get("execution", {
                "company_name": row["company_name"],
                "reconcile": self.auto_reconcile,
                "discover_blueprint": self.auto_discover_blueprints,
            })
            request = CrawlRequest(company_id=row["company_id"], website=row["career_url"], **options)
            batch_num = int(row["batch_number"])
            if target_queue == "crawl_browser" and checkpoint.get("handoff") != "pagination":
                queued, _ = self._enqueue_browser_handoff(
                    workflow=workflow,
                    request=request,
                    company_id=row["company_id"],
                    run_id=row["operation_id"],
                    version=row["blueprint_version"],
                    batch=batch_num,
                    expected_checkpoint=checkpoint.get("expected_checkpoint"),
                    effective_limit=request.batch_page_limit or self.batch_page_limit,
                )
            else:
                queued, _ = self._enqueue_continuation(
                    workflow=workflow, request=request, company_id=row["company_id"],
                    run_id=row["operation_id"], version=row["blueprint_version"],
                    batch=max(0, batch_num - 1), next_request=checkpoint,
                    effective_limit=request.batch_page_limit or self.batch_page_limit,
                    target_queue=target_queue,
                )
            if queued:
                result["continuations_recovered"] += 1
                result["company_ids"].add(row["company_id"])
            else:
                result["continuations_failed"] += 1
        return result

    def recover_continuations(self, *, limit: int = 50) -> set[str]:
        """Retry durable handoffs using the original deterministic queue key."""
        return set(self.recover_pending_work(limit=limit)["company_ids"])

    def _enqueue_browser_handoff(
        self,
        *,
        workflow: CrawlWorkflow,
        request: CrawlRequest,
        company_id: str,
        run_id: str,
        version: Optional[int],
        batch: int,
        expected_checkpoint: Optional[dict[str, Any]],
        effective_limit: int,
    ) -> tuple[bool, Optional[str]]:
        if self.dispatcher is None or not self.browser_queue_enabled:
            return False, "Browser crawl queue is not configured for Chromium handoff"
        handoff_key = f"crawl-browser:{company_id}:{run_id}:b{batch}"
        handoff_payload: dict[str, Any] = {
            "task_key": handoff_key,
            "task_type": "crawl_browser",
            "company_id": company_id,
            "website": request.website,
            **self._continuation_settings(request, effective_limit),
            "run_id": run_id,
            "batch_number": batch,
            "expected_checkpoint": expected_checkpoint,
        }
        if version is not None:
            handoff_payload["blueprint_version"] = version
        try:
            self.dispatcher.enqueue("crawl_browser", task_key=handoff_key, payload=handoff_payload)
            workflow.mark_work_submitted(run_id, batch)
            return True, None
        except Exception as exc:
            return False, f"Browser handoff enqueue failed: {exc}"

    def _enqueue_continuation(
        self,
        *,
        workflow: CrawlWorkflow,
        request: CrawlRequest,
        company_id: str,
        run_id: str,
        version: int,
        batch: int,
        next_request: dict[str, Any],
        effective_limit: int,
        target_queue: str = "crawl",
    ) -> tuple[bool, Optional[str]]:
        if self.dispatcher is None:
            return False, None
        resolved_queue = target_queue if (target_queue == "crawl_browser" and self.browser_queue_enabled) else "crawl"
        prefix = "crawl-browser" if resolved_queue == "crawl_browser" else "crawl"
        cont_task_key = f"{prefix}:{company_id}:{run_id}:b{batch + 1}"
        cont_payload = {
            "task_key": cont_task_key,
            "task_type": "continuation",
            "company_id": company_id,
            "website": request.website,
            **(next_request.get("execution") or self._continuation_settings(request, effective_limit)),
            "run_id": run_id,
            "blueprint_version": version,
            "batch_number": batch + 1,
            "expected_checkpoint": next_request,
        }
        try:
            self.dispatcher.enqueue(resolved_queue, task_key=cont_task_key, payload=cont_payload)
            workflow.mark_work_submitted(run_id, batch + 1)
            return True, None
        except Exception as exc:
            return False, f"Continuation enqueue failed: {exc}"

    def _discover_and_execute(
        self,
        request: CrawlRequest,
        company_id: str,
        workflow: CrawlWorkflow,
        *,
        token=None,
        previous_count=None,
        previous_blueprint: Optional[dict[str, Any]] = None,
        initial_error: Optional[str] = None,
        initial_response: Optional[httpx.Response] = None,
        prefetched_responses: Optional[dict[str, httpx.Response]] = None,
        is_repair: bool = False,
        reconcile_enabled: bool = False,
    ) -> CrawlResponse:
        # A repair of a terminal run needs a new ID. A fresh scheduled attempt
        # following a failed version can keep its assigned ID.
        prior_attempts = (request.expected_checkpoint or {}).get("discovery_attempts", 0) if request.batch_number else 0
        run_id = request.run_id or str(uuid4())
        if token is None and is_repair and request.run_id and workflow.get_run(request.run_id):
            run_id = str(uuid4())
        summary = dict(
            crawl_run_id=run_id,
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
            strategy_used="blueprint_repair" if is_repair else "blueprint_discovery",
            blueprint_version=None,
            batch_number=0,
        )
        if prior_attempts >= MAX_DISCOVERY_ATTEMPTS:
            (self.sub_repo or SubscriptionRepository()).flag_human_review(company_id, crawl_status="failed")
            return CrawlResponse(**summary, status="failed", needs_human_review=True,
                                 discovery_attempts=prior_attempts, error_message=initial_error)
        token = token or workflow.claim_discovery(
            company_id,
            run_id,
            ttl=900,
            company_name=request.company_name[0],
            career_url=request.website,
        )
        if token is None:
            return CrawlResponse(**summary, status="failed", error_message="Crawl lease unavailable")

        effective_limit = request.batch_page_limit or self.batch_page_limit

        existing_versions = [row["version"] for row in workflow.list_blueprints(company_id)]
        provisional_version = (max(existing_versions) + 1) if existing_versions else 1

        try:
            with SiteClient() as client:
                disc = discover_or_repair_blueprint(
                    website=request.website,
                    company_id=company_id,
                    run_id=run_id,
                    client=client,
                    candidate_version=provisional_version,
                    batch_page_limit=effective_limit,
                    discover_pagination=True,
                    max_jobs=request.max_jobs,
                    previous_job_count=previous_count,
                    previous_blueprint=previous_blueprint,
                    initial_error=initial_error,
                    initial_response=initial_response,
                    prefetched_responses=prefetched_responses,
                    generator=self.blueprint_generator,
                    max_attempts=MAX_DISCOVERY_ATTEMPTS - prior_attempts,
                    allow_browser=self.allow_browser,
                )
        except BrowserRequiredError as exc:
            handoff_req = {
                "target_queue": "crawl_browser",
                "handoff": "discovery_browser",
                "execution": self._continuation_settings(request, effective_limit),
                "expected_checkpoint": None,
            }
            if self.browser_queue_enabled and workflow.handoff_to_browser(token, 0, None, handoff_req):
                queued, enqueue_err = self._enqueue_browser_handoff(
                    workflow=workflow,
                    request=request,
                    company_id=company_id,
                    run_id=run_id,
                    version=None,
                    batch=0,
                    expected_checkpoint=None,
                    effective_limit=effective_limit,
                )
                return CrawlResponse(
                    **summary,
                    status="running" if queued else "failed",
                    stop_reason="browser_handoff",
                    continuation_queued=queued,
                    error_message=enqueue_err,
                )
            error = str(exc) or "Browser worker required"
            workflow.fail_discovery(token, error)
            return CrawlResponse(**summary, status="failed", error_message=error)
        except SiteAccessError as exc:
            error = str(exc) or type(exc).__name__
            if workflow.fail_discovery(token, error):
                (self.sub_repo or SubscriptionRepository()).record_access_failure(company_id)
            return CrawlResponse(**summary, status="failed", error_message=error, needs_human_review=True)
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            if workflow.fail_discovery(token, error):
                (self.sub_repo or SubscriptionRepository()).flag_human_review(company_id, crawl_status="failed")
            return CrawlResponse(**summary, status="failed", error_message=error, needs_human_review=True)

        if not disc.success or disc.blueprint is None or disc.batch_result is None or disc.verification is None:
            error = disc.error_message or "Blueprint discovery failed after three unsuccessful attempts"
            if workflow.fail_discovery(token, error):
                (self.sub_repo or SubscriptionRepository()).flag_human_review(company_id, crawl_status="failed")
            return CrawlResponse(
                **summary,
                status="failed",
                error_message=error,
                needs_human_review=True,
                discovery_attempts=disc.attempts,
            )

        batch_res = disc.batch_result
        verification = disc.verification

        if batch_res.stop_reason == "batch_limit_reached" and batch_res.next_request is not None:
            target_queue = "crawl_browser" if disc.blueprint.get("render") and self.browser_queue_enabled else "crawl"
            batch_res.next_request["execution"] = self._continuation_settings(request, effective_limit)
            batch_res.next_request["discovery_attempts"] = prior_attempts + disc.attempts
            batch_res.next_request["target_queue"] = target_queue
            batch_res.next_request["handoff"] = "pagination"
            # When reconciliation is enabled, keep multi-batch replacements as 'candidate' until the final batch passes verification
            new_version = workflow.commit_discovered(
                token,
                disc.blueprint,
                batch_res.batch_jobs,
                next_request=batch_res.next_request,
                promote=not reconcile_enabled,
            )
            if new_version is None:
                return CrawlResponse(
                    **summary,
                    status="failed",
                    error_message="Crawl lease expired",
                    discovery_attempts=disc.attempts,
                )
            batch_res.source_evidence["version"] = new_version
            if batch_res.checkpoint_payload is not None:
                payload = {**batch_res.checkpoint_payload, "blueprint_version": new_version}
                self.checkpoint_store.save(run_id, payload)
            continuation_queued, enqueue_error = self._enqueue_continuation(
                workflow=workflow,
                request=request,
                company_id=company_id,
                run_id=run_id,
                version=new_version,
                batch=0,
                next_request=batch_res.next_request,
                effective_limit=effective_limit,
                target_queue=target_queue,
            )
            summary["blueprint_version"] = new_version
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
                verification_outcome=verification.outcome,
                verification_reason=verification.reason,
                verification_reasons=verification.reasons,
                blueprint_discovered=not is_repair,
                blueprint_repaired=is_repair,
                discovery_attempts=disc.attempts,
                continuation_queued=continuation_queued,
                next_request=batch_res.next_request,
                error_message=enqueue_error,
            )

        run_error = batch_res.error_message
        if reconcile_enabled:
            rec = reconcile_crawl_run(
                config=self.repository.config,
                sub_repo=self.sub_repo,
                run_id=run_id,
                company_id=company_id,
                company_name=request.company_name,
                career_url=request.website,
                verification=verification,
                source_evidence=batch_res.source_evidence,
                target_job=request.target_job,
                candidate_blueprint=disc.blueprint,
                permitted_hosts=set(disc.blueprint["allowed_hosts"]),
                lease_token=token,
                expected_batch=0,
                expected_checkpoint=None,
                stage_jobs_for_run=batch_res.batch_jobs,
            )
            if not rec.applied and not rec.deduplicated:
                return CrawlResponse(
                    **summary,
                    status="failed",
                    error_message=rec.error_message or "Crawl lease expired",
                    discovery_attempts=disc.attempts,
                )
            self.checkpoint_store.delete(run_id)
            if batch_res.needs_human_review:
                (self.sub_repo or SubscriptionRepository()).flag_human_review(company_id, crawl_status="partial")
            if rec.blueprint_version is not None:
                batch_res.source_evidence["version"] = rec.blueprint_version
            summary["blueprint_version"] = rec.blueprint_version
            summary["discovered_count"] = len(batch_res.batch_jobs)
            summary["created_count"] = rec.created_count
            summary["updated_count"] = rec.updated_count
            summary["unchanged_count"] = rec.unchanged_count
            summary["deactivated_count"] = rec.deactivated_count
            return CrawlResponse(
                **summary,
                status=rec.crawl_status,
                staged_jobs=batch_res.batch_jobs,
                source_evidence=batch_res.source_evidence,
                reported_total=batch_res.reported_total,
                paging_controls=batch_res.paging_controls,
                pages_fetched=batch_res.total_pages_fetched,
                stop_reason=batch_res.stop_reason,
                verification_outcome=rec.outcome,
                verification_reason=verification.reason,
                verification_reasons=verification.reasons,
                blueprint_discovered=(not is_repair) and rec.promoted_blueprint_version is not None,
                blueprint_repaired=is_repair and rec.promoted_blueprint_version is not None,
                discovery_attempts=disc.attempts,
                reconciled=rec.applied,
                deduplicated=rec.deduplicated,
                needs_human_review=batch_res.needs_human_review,
                error_message=run_error or rec.error_message,
                jobs=[JobRecord(**j) for j in rec.jobs],
            )

        new_version = workflow.commit_discovered(
            token,
            disc.blueprint,
            batch_res.batch_jobs,
            outcome=verification.outcome,
            error=run_error,
        )
        if new_version is None:
            return CrawlResponse(
                **summary,
                status="failed",
                error_message="Crawl lease expired",
                discovery_attempts=disc.attempts,
            )
        batch_res.source_evidence["version"] = new_version
        self.checkpoint_store.delete(run_id)
        if batch_res.needs_human_review:
            (self.sub_repo or SubscriptionRepository()).flag_human_review(company_id, crawl_status="partial")
        summary["blueprint_version"] = new_version
        summary["discovered_count"] = len(batch_res.batch_jobs)
        return CrawlResponse(
            **summary,
            status="partial",
            staged_jobs=batch_res.batch_jobs,
            source_evidence=batch_res.source_evidence,
            reported_total=batch_res.reported_total,
            paging_controls=batch_res.paging_controls,
            pages_fetched=batch_res.total_pages_fetched,
            stop_reason=batch_res.stop_reason,
            verification_outcome=verification.outcome,
            verification_reason=verification.reason,
            verification_reasons=verification.reasons,
            blueprint_discovered=not is_repair,
            blueprint_repaired=is_repair,
            discovery_attempts=disc.attempts,
            needs_human_review=batch_res.needs_human_review,
            error_message=run_error,
        )

    def _execute_saved(
        self,
        request: CrawlRequest,
        company_id: str,
        workflow: CrawlWorkflow,
        saved,
        *,
        token=None,
        previous_count=None,
        discover_enabled: bool = False,
        reconcile_enabled: bool = False,
    ):
        batch = request.batch_number
        run_id = request.run_id or str(uuid4())
        expected = request.expected_checkpoint if batch > 0 else None
        version = saved["version"] if saved else request.blueprint_version
        summary = dict(crawl_run_id=run_id, company_id=company_id, company_name=request.company_name,
                       target_job=request.target_job, career_url=request.website, discovered_count=0,
                       created_count=0, updated_count=0, unchanged_count=0, deactivated_count=0,
                       extraction_failed_count=0, strategy_used="blueprint",
                       blueprint_version=version, batch_number=batch)
        if version is None or (batch == 0 and (not saved or saved["status"] != "active")):
            return CrawlResponse(**summary, status="failed", error_message="Blueprint requires repair")

        token = token or workflow.claim(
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

        if batch:
            previous_count = self._previous_count(workflow, company_id)
            saved = workflow.get_blueprint(company_id, version)
            if not saved:
                return CrawlResponse(**summary, status="failed", error_message="Missing pinned blueprint")
        effective_limit = request.batch_page_limit or self.batch_page_limit
        redis_state = self.checkpoint_store.load(run_id) if batch > 0 else None
        prior_staged = workflow.get_staged_jobs(run_id) if batch > 0 else None
        prefetched: dict[str, httpx.Response] = {}
        validating = True
        try:
            rule = Blueprint.model_validate(saved["blueprint_json"])
            validate_source_scope(rule, request.website)
            validating = False
            if rule.render and not self.allow_browser:
                handoff_req = {
                    "target_queue": "crawl_browser",
                    "handoff": "blueprint_browser",
                    "execution": self._continuation_settings(request, effective_limit),
                    "expected_checkpoint": expected,
                }
                if self.browser_queue_enabled and workflow.handoff_to_browser(token, batch, expected, handoff_req):
                    queued, enqueue_err = self._enqueue_browser_handoff(
                        workflow=workflow,
                        request=request,
                        company_id=company_id,
                        run_id=run_id,
                        version=version,
                        batch=batch,
                        expected_checkpoint=expected,
                        effective_limit=effective_limit,
                    )
                    return CrawlResponse(
                        **summary,
                        status="running" if queued else "failed",
                        stop_reason="browser_handoff",
                        continuation_queued=queued,
                        error_message=enqueue_err,
                    )
                raise BrowserRequiredError("Blueprint requires Chromium browser worker")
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
                    prefetched_responses=prefetched,
                )
            batch_res.source_evidence["version"] = version
            capped = batch_res.apply_cap(
                request.max_jobs, len(prior_staged or []), bool((expected or {}).get("capped"))
            )
        except Exception as exc:
            access = isinstance(exc, SiteAccessError)
            error = str(exc) or type(exc).__name__
            is_empty_only = isinstance(saved.get("blueprint_json"), dict) and saved["blueprint_json"].get("type") == "empty_only"
            committed = workflow.advance(
                token, batch, expected, [], staged_only=True, error=error,
                invalid_rule=(not access or isinstance(exc, UnsafeDestination)) and (validating or not (discover_enabled and is_empty_only)),
            )
            self.checkpoint_store.delete(run_id)
            if access:
                if committed:
                    (self.sub_repo or SubscriptionRepository()).record_access_failure(company_id)
                return CrawlResponse(**summary, status="failed", error_message=error, needs_human_review=True)
            # Schema/scope failures stop this attempt. The fourth failure marks the
            # version failed. Selector compilation and extraction errors can be repaired.
            if validating and isinstance(exc, ValueError):
                return CrawlResponse(**summary, status="failed", error_message=error)
            if discover_enabled and committed:
                workflow.deactivate_blueprint(company_id, version)
                captured_page = prefetched.get(request.website)
                return self._discover_and_execute(
                    request,
                    company_id,
                    workflow,
                    previous_count=previous_count,
                    previous_blueprint=saved["blueprint_json"],
                    initial_error=error,
                    initial_response=captured_page,
                    prefetched_responses=prefetched,
                    is_repair=True,
                    reconcile_enabled=reconcile_enabled,
                )
            return CrawlResponse(**summary, status="failed", error_message=error, needs_human_review=False)

        if batch_res.stop_reason == "batch_limit_reached" and batch_res.next_request is not None:
            target_queue = "crawl_browser" if rule.render and self.browser_queue_enabled else "crawl"
            batch_res.next_request["execution"] = self._continuation_settings(request, effective_limit)
            batch_res.next_request["target_queue"] = target_queue
            batch_res.next_request["handoff"] = "pagination"
            if expected and "discovery_attempts" in expected:
                batch_res.next_request["discovery_attempts"] = expected["discovery_attempts"]
            if not workflow.advance(token, batch, expected, batch_res.batch_jobs,
                                    next_request=batch_res.next_request):
                return CrawlResponse(**summary, status="failed", error_message="Crawl lease expired")
            if batch_res.checkpoint_payload is not None:
                self.checkpoint_store.save(run_id, batch_res.checkpoint_payload)
            continuation_queued, enqueue_error = self._enqueue_continuation(
                workflow=workflow,
                request=request,
                company_id=company_id,
                run_id=run_id,
                version=version,
                batch=batch,
                next_request=batch_res.next_request,
                effective_limit=effective_limit,
                target_queue=target_queue,
            )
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
        if verification.outcome == "INVALID" and discover_enabled and saved["status"] in ("active", "candidate"):
            if not workflow.advance(token, batch, expected, batch_res.batch_jobs,
                                    outcome=verification.outcome, error=run_error):
                return CrawlResponse(**summary, status="failed", error_message="Crawl lease expired")
            self.checkpoint_store.delete(run_id)
            workflow.deactivate_blueprint(company_id, version)
            captured_page = prefetched.get(request.website)
            repair_err = f"Verification returned INVALID: {verification.reason}"
            if (
                rule.type == "html_list"
                and rule.selector
                and verification.reason.startswith("unexplained_zero_results")
            ):
                repair_err += (
                    f" (CSS selector {rule.selector!r} matched 0 cards; if job listings exist in the source, "
                    "fix the selector instead of switching to empty_only)"
                )
            return self._discover_and_execute(
                request,
                company_id,
                workflow,
                previous_count=previous_count,
                previous_blueprint=saved["blueprint_json"],
                initial_error=repair_err,
                initial_response=captured_page,
                prefetched_responses=prefetched,
                is_repair=True,
                reconcile_enabled=reconcile_enabled,
            )

        if reconcile_enabled:
            rec = reconcile_crawl_run(
                config=self.repository.config,
                sub_repo=self.sub_repo,
                run_id=run_id,
                company_id=company_id,
                company_name=request.company_name,
                career_url=request.website,
                verification=verification,
                source_evidence=batch_res.source_evidence,
                target_job=request.target_job,
                blueprint_version=version,
                candidate_version=(version if saved["status"] == "candidate" else None),
                lease_token=token,
                expected_batch=batch,
                expected_checkpoint=expected,
                stage_jobs_for_run=batch_res.batch_jobs,
            )
            if not rec.applied and not rec.deduplicated:
                return CrawlResponse(**summary, status="failed", error_message=rec.error_message or "Crawl lease expired")
            self.checkpoint_store.delete(run_id)
            if batch_res.needs_human_review:
                (self.sub_repo or SubscriptionRepository()).flag_human_review(company_id, crawl_status="partial")
            all_staged = workflow.get_staged_jobs(run_id) if batch > 0 else batch_res.batch_jobs
            if request.max_jobs:
                all_staged = all_staged[:request.max_jobs]
            summary["blueprint_version"] = rec.blueprint_version or version
            summary["discovered_count"] = len(all_staged)
            summary["created_count"] = rec.created_count
            summary["updated_count"] = rec.updated_count
            summary["unchanged_count"] = rec.unchanged_count
            summary["deactivated_count"] = rec.deactivated_count
            return CrawlResponse(
                **summary,
                status=rec.crawl_status,
                staged_jobs=all_staged,
                source_evidence=batch_res.source_evidence,
                reported_total=batch_res.reported_total,
                paging_controls=batch_res.paging_controls,
                pages_fetched=batch_res.total_pages_fetched,
                stop_reason=batch_res.stop_reason,
                verification_outcome=rec.outcome,
                verification_reason=verification.reason,
                verification_reasons=verification.reasons,
                reconciled=rec.applied,
                deduplicated=rec.deduplicated,
                needs_human_review=batch_res.needs_human_review,
                error_message=run_error or rec.error_message,
                jobs=[JobRecord(**j) for j in rec.jobs],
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
        allow_initial_discovery = not self.discovery_configured and "discover_blueprint" not in request.model_fields_set
        # The scheduler freezes explicit settings at dispatch, including False.
        if not scheduled or "discover_blueprint" not in request.model_fields_set:
            request = request.model_copy(update={"discover_blueprint": self.auto_discover_blueprints or request.discover_blueprint})
        if not scheduled or "reconcile" not in request.model_fields_set:
            request = request.model_copy(update={"reconcile": self.auto_reconcile or request.reconcile})
        if not self.repository.config.is_postgres:
            if request.reconcile or request.discover_blueprint or request.batch_number or request.blueprint_version:
                raise ValueError("V6 requires PostgreSQL for verified inventory writes")
            return self._crawl_legacy(request, company_id, scheduled)
        while True:
            with CrawlWorkflow(self.repository.config) as workflow:
                request = self._resume_settings(request, company_id, workflow)
                result = self._crawl_v6(request, company_id, workflow, allow_initial_discovery)
            if (not scheduled or result.status != "partial" or result.needs_human_review
                    or result.stop_reason not in {"failed_fetch", "duplicate_page", "repeated_cursor", "repeated_request"}
                    or result.verification_outcome != "PARTIAL" or request.partial_retry >= 2):
                return result
            # A reconciled run is immutable. Restart at page one with a stable
            # child identity and carry the remaining budget across checkpoints.
            request = request.model_copy(update={
                "partial_retry": request.partial_retry + 1,
                "run_id": str(uuid5(NAMESPACE_URL, f"crawl-retry:{result.crawl_run_id}")),
                "blueprint_version": None, "batch_number": 0, "expected_checkpoint": None,
            })

    @staticmethod
    def _resume_settings(request, company_id, workflow):
        if request.batch_number and request.run_id:
            # Use only persisted settings. claim() still fences stale deliveries.
            run = workflow.get_run(request.run_id)
            if run and run["company_id"] == company_id:
                settings = (run["checkpoint"] or {}).get("execution")
                if settings:
                    # The queue carries the page budget. A manual resume may use a
                    # different worker budget without changing the run-wide job cap.
                    request = CrawlRequest.model_validate({
                        **request.model_dump(), **settings, "batch_page_limit": request.batch_page_limit,
                    })
        return request

    def _previous_count(self, workflow, company_id):
        active_count = workflow.active_count(company_id)
        site = self.sub_repo.get_company(company_id) if self.sub_repo is not None else None
        count = site.get("last_successful_job_count") if site else None
        return count if count is not None else active_count or None

    def _crawl_v6(self, request, company_id, workflow, allow_initial_discovery):
        discover_enabled = request.discover_blueprint
        reconcile_enabled = request.reconcile
        if reconcile_enabled and self.sub_repo is not None:
            deliver_site_metadata(self.repository.config, self.sub_repo, company_id)
        if reconcile_enabled and request.run_id:
            existing_run = workflow.get_run(request.run_id)
            if (
                existing_run
                and existing_run["company_id"] == company_id
                and existing_run.get("reconciled_at") is not None
            ):
                return CrawlResponse(
                    crawl_run_id=request.run_id,
                    status=existing_run["status"],
                    company_id=company_id,
                    company_name=request.company_name,
                    target_job=request.target_job,
                    career_url=request.website,
                    strategy_used="blueprint",
                    blueprint_version=existing_run["blueprint_version"],
                    batch_number=request.batch_number,
                    verification_outcome=existing_run["verification_status"],
                    discovered_count=int(existing_run.get("discovered_count") or 0),
                    created_count=int(existing_run.get("created_count") or 0),
                    updated_count=int(existing_run.get("updated_count") or 0),
                    unchanged_count=int(existing_run.get("unchanged_count") or 0),
                    deactivated_count=int(existing_run.get("deactivated_count") or 0),
                    extraction_failed_count=0,
                    reconciled=False,
                    deduplicated=True,
                    error_message=existing_run.get("error_message"),
                )
        if request.batch_number > 0:
            return self._execute_saved(
                request, company_id, workflow, None,
                discover_enabled=discover_enabled, reconcile_enabled=reconcile_enabled,
            )
        run_id = request.run_id or str(uuid4())
        request = request.model_copy(update={"run_id": run_id})
        token = workflow.claim_discovery(company_id, run_id, ttl=900,
                                         company_name=request.company_name[0], career_url=request.website)

        def failed(message, review=False):
            if token:
                workflow.fail_discovery(token, message)
            return CrawlResponse(crawl_run_id=run_id, company_id=company_id, company_name=request.company_name,
                                 career_url=request.website, target_job=request.target_job, status="failed",
                                 discovered_count=0, created_count=0, updated_count=0, unchanged_count=0,
                                 deactivated_count=0, extraction_failed_count=0, error_message=message,
                                 needs_human_review=review)

        if token is None:
            return failed("Crawl lease unavailable")
        previous_count = self._previous_count(workflow, company_id)
        try:
            validate_url(request.website)
        except UnsafeDestination as exc:
            if self.sub_repo is not None:
                self.sub_repo.record_access_failure(company_id)
            return failed(str(exc), True)
        saved = workflow.current_rule(company_id)
        if saved and saved["status"] == "active":
            if not workflow.pin_active(token, saved["version"]):
                return failed("Blueprint changed during claim")
            return self._execute_saved(
                request, company_id, workflow, saved, token=token, previous_count=previous_count,
                discover_enabled=discover_enabled, reconcile_enabled=reconcile_enabled,
            )
        if not discover_enabled and (saved or not allow_initial_discovery):
            return failed("No active blueprint and discovery disabled")
        return self._discover_and_execute(
            request, company_id, workflow, token=token, previous_count=previous_count,
            previous_blueprint=saved["blueprint_json"] if saved else None,
            initial_error="Previous blueprint marked failed" if saved else None,
            is_repair=bool(saved), reconcile_enabled=reconcile_enabled,
        )

    def _crawl_legacy(self, request, company_id, scheduled):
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
        if self.repository.config.is_postgres:
            return RetryExtractionsResponse(attempted=0, succeeded=0, still_failed=0,
                                            errors=["V6 requires a verified crawl"])
        return self._retry_legacy(request)

    def _retry_legacy(self, request):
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
