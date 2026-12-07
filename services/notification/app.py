"""FastAPI HTTP entrypoint for the JobPostingTracker Notification service (V2 Step 3)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import PlainTextResponse, Response

from databases.jobs.repository import JobRepository, MySQLConfig
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository

from .models import (
    DigestDeliveryResult,
    ManualPipelineRequest,
    ManualPipelineResponse,
    RetryDigestsRequest,
    SendDigestsRequest,
)
from .providers import EmailProvider, build_default_provider
from .service import NotificationService


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTBOX_DIR = Path(__file__).resolve().parent / "outbox"
load_dotenv(REPO_ROOT / ".env")


class PrettyJSONResponse(Response):
    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return (json.dumps(content, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _render_deliveries_text(deliveries: list[DigestDeliveryResult], header: str = "") -> str:
    lines: list[str] = []
    if header:
        lines.append(header)
        lines.append("=" * 80)
    for d in deliveries:
        lines.append(
            f"Digest: {d.digest_id} | user={d.user_id} ({d.email}) | "
            f"status={d.status} | jobs={d.job_count} | provider={d.provider_name or 'N/A'}"
        )
        if d.preview_path:
            lines.append(f"  outbox_file={d.preview_path}")
        if d.error_message:
            lines.append(f"  error={d.error_message}")
        for idx, job in enumerate(d.jobs, start=1):
            lines.append(
                f"  {idx}. company_name={job.company_name} | target_job={job.target_job} | "
                f"{job.title} | {job.location or 'N/A'} | {job.canonical_url}"
            )
    if not deliveries:
        lines.append("(no deliveries)")
    return "\n".join(lines) + "\n"


def create_app(
    *,
    job_config: Optional[MySQLConfig] = None,
    user_config: Optional[MySQLConfig] = None,
    sub_config: Optional[MySQLConfig] = None,
    email_provider: Optional[EmailProvider] = None,
) -> FastAPI:
    job_repo = JobRepository(config=job_config)
    user_repo = UserRepository(config=user_config)
    sub_repo = SubscriptionRepository(config=sub_config)
    provider = email_provider or build_default_provider(DEFAULT_OUTBOX_DIR)

    notification_service = NotificationService(
        job_repo=job_repo,
        user_repo=user_repo,
        sub_repo=sub_repo,
        email_provider=provider,
    )

    app = FastAPI(
        title="JobPostingTracker Notification Service (V2 Step 3)",
        version="2.0.0-step3",
        description="Matches stored jobs to subscriptions, persists digests, and delivers emails safely.",
        default_response_class=PrettyJSONResponse,
    )
    app.state.notification_service = notification_service
    app.state.user_repo = user_repo

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "notification",
            "email_provider": getattr(provider, "name", "custom"),
            "databases": {
                "jobs": job_repo.config.database,
                "users": user_repo.config.database,
                "subscriptions": sub_repo.config.database,
            },
        }

    @app.post("/pipeline/run", response_model=ManualPipelineResponse)
    @app.post("/api/v1/pipeline/run", response_model=ManualPipelineResponse)
    def run_pipeline(
        request: ManualPipelineRequest,
        output: Literal["json", "text"] = Query(default="json"),
    ) -> Any:
        try:
            result = notification_service.run_manual_pipeline(request)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        if output == "text":
            crawl_lines = [f"Manual Pipeline (digest_key={result.digest_key})"]
            for c in result.crawled_companies:
                crawl_lines.append(
                    f"Crawled {c.company_id} {c.company_name} (subscribers={c.subscriber_count}): "
                    f"status={c.crawl_status} discovered={c.discovered_count} "
                    f"created={c.created_count} updated={c.updated_count} unchanged={c.unchanged_count}"
                )
            return PlainTextResponse(
                _render_deliveries_text(result.deliveries, header="\n".join(crawl_lines))
            )
        return result

    @app.post("/digests/send", response_model=list[DigestDeliveryResult])
    @app.post("/api/v1/digests/send", response_model=list[DigestDeliveryResult])
    def send_digests(
        request: SendDigestsRequest,
        output: Literal["json", "text"] = Query(default="json"),
    ) -> Any:
        try:
            deliveries = notification_service.send_digests(
                user_id=request.user_id,
                digest_key=request.digest_key,
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        if output == "text":
            return PlainTextResponse(_render_deliveries_text(deliveries, header="Digest Send Results"))
        return deliveries

    @app.post("/digests/retry", response_model=list[DigestDeliveryResult])
    @app.post("/api/v1/digests/retry", response_model=list[DigestDeliveryResult])
    def retry_digests(
        request: RetryDigestsRequest,
        output: Literal["json", "text"] = Query(default="json"),
    ) -> Any:
        try:
            deliveries = notification_service.retry_failed_digests(
                user_id=request.user_id,
                digest_id=request.digest_id,
                limit=request.limit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        if output == "text":
            return PlainTextResponse(_render_deliveries_text(deliveries, header="Digest Retry Results"))
        return deliveries

    @app.get("/digests")
    @app.get("/api/v1/digests")
    def list_digests(
        user_id: Optional[str] = Query(default=None),
        status: Optional[str] = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> list[dict[str, Any]]:
        return user_repo.list_digests(user_id=user_id, status=status, limit=limit)

    @app.get("/digests/{digest_id:path}")
    @app.get("/api/v1/digests/{digest_id:path}")
    def get_digest(digest_id: str) -> dict[str, Any]:
        row = user_repo.get_digest(digest_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Digest not found: {digest_id}")
        return row

    return app


app = create_app()
