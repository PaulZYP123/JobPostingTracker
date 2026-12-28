"""FastAPI HTTP entrypoint for the JobPostingTracker Crawler service (V2 Step 1)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, Query
from fastapi.responses import PlainTextResponse, Response

from databases.jobs.repository import JobRepository, MySQLConfig
from databases.subscriptions.repository import SubscriptionRepository

from .models import (
    CrawlRequest,
    CrawlResponse,
    JobRecord,
    RetryExtractionsRequest,
    RetryExtractionsResponse,
)
from .service import CrawlerService


REPO_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(REPO_ROOT / ".env")


class PrettyJSONResponse(Response):
    """JSON response formatted line by line with 2-space indentation for clean terminal viewing."""

    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return (json.dumps(content, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _render_crawl_text(result: CrawlResponse) -> str:
    lines = [
        f"Company:     {result.company_name} ({result.company_id})",
        f"Target Jobs: {result.target_job}",
        f"Website:     {result.career_url}",
        f"Status:      {result.status} (strategy: {result.strategy_used or 'N/A'})",
        f"Run ID:      {result.crawl_run_id}",
        (
            f"Summary:     discovered={result.discovered_count} created={result.created_count} "
            f"updated={result.updated_count} unchanged={result.unchanged_count} "
            f"deactivated={result.deactivated_count} failed={result.extraction_failed_count}"
        ),
    ]
    if result.error_message:
        lines.append(f"Note:        {result.error_message}")
    lines.append("-" * 80)
    for idx, job in enumerate(result.jobs, start=1):
        lines.append(
            f"{idx}. company_name={job.company_name} | target_job={job.target_job} | "
            f"{job.title} | {job.location or 'N/A'} | "
            f"{job.department or 'N/A'} | posted: {job.posted_at or 'N/A'} | {job.canonical_url}"
        )
    if not result.jobs:
        lines.append("(no jobs returned)")
    return "\n".join(lines) + "\n"


def create_app(
    mysql_config: Optional[MySQLConfig] = None,
    sub_config: Optional[MySQLConfig] = None,
    *,
    auto_discover_blueprints: Optional[bool] = None,
    auto_reconcile: Optional[bool] = None,
) -> FastAPI:
    config = mysql_config or MySQLConfig.from_env()
    repository = JobRepository(config=config)
    sub_repo = SubscriptionRepository(config=sub_config) if sub_config is not None else None
    crawler_service = CrawlerService(
        repository=repository,
        sub_repo=sub_repo,
        auto_discover_blueprints=auto_discover_blueprints,
        auto_reconcile=auto_reconcile,
    )

    app = FastAPI(
        title="JobPostingTracker Crawler Service (V2 Step 1)",
        version="2.0.0-step1",
        description="Crawls company career pages, extracts structured job listings, and persists them to MySQL.",
        default_response_class=PrettyJSONResponse,
    )
    app.state.repository = repository
    app.state.sub_repo = sub_repo
    app.state.crawler_service = crawler_service

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "crawler",
            "database_engine": config.engine,
            "db_host": config.host,
            "database": config.database,
            "mysql_host": config.host,
            "mysql_database": config.database,
        }

    @app.post("/crawl", response_model=CrawlResponse)
    @app.post("/api/v1/crawl", response_model=CrawlResponse)
    def crawl(
        request: CrawlRequest,
        output: Literal["json", "text"] = Query(
            default="json",
            description="Response format: 'json' (pretty-printed line by line) or 'text' (one job per line).",
        ),
    ) -> Any:
        result = crawler_service.crawl_company(request)
        if output == "text":
            return PlainTextResponse(_render_crawl_text(result))
        return result

    @app.get("/jobs", response_model=list[JobRecord])
    @app.get("/api/v1/jobs", response_model=list[JobRecord])
    def list_jobs(
        company_id: Optional[str] = Query(default=None),
        active_only: bool = Query(default=True),
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> list[JobRecord]:
        rows = repository.list_jobs(
            company_id=company_id,
            active_only=active_only,
            limit=limit,
            offset=offset,
        )
        return [JobRecord(**row) for row in rows]

    @app.get("/crawl-runs")
    @app.get("/api/v1/crawl-runs")
    def list_crawl_runs(
        company_id: Optional[str] = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
    ) -> list[dict[str, Any]]:
        return repository.list_crawl_runs(company_id=company_id, limit=limit)

    @app.post("/extractions/retry", response_model=RetryExtractionsResponse)
    @app.post("/api/v1/extractions/retry", response_model=RetryExtractionsResponse)
    def retry_extractions(request: RetryExtractionsRequest) -> RetryExtractionsResponse:
        return crawler_service.retry_failed_extractions(request)

    return app


app = create_app()
