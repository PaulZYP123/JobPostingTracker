"""Notification matching, digest persistence, delivery, and retry orchestration (V2 Step 3)."""

from __future__ import annotations

import html
from datetime import datetime, timezone
from typing import Any, Optional

from databases.jobs.repository import JobRepository
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.crawler.models import CrawlRequest
from services.crawler.service import CrawlerService

from .models import (
    CompanyCrawlSummary,
    DigestDeliveryResult,
    DigestJobItem,
    ManualPipelineRequest,
    ManualPipelineResponse,
)
from .providers import (
    EmailDeliveryError,
    EmailProvider,
    OutboundEmail,
    UncertainDeliveryError,
)


def default_digest_key() -> str:
    """Default stable daily digest key in UTC (YYYY-MM-DD)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def make_digest_id(user_id: str, digest_key: str) -> str:
    """Deterministic stable digest identifier for idempotent processing and provider dedupe."""
    return f"digest:{user_id}:{digest_key}"


def job_matches_target_roles(job: dict[str, Any], target_jobs: list[str]) -> bool:
    """Return True if target_jobs is empty or any target role matches title/department."""
    if not target_jobs:
        return True
    haystack = " ".join(
        [
            str(job.get("title") or ""),
            str(job.get("department") or ""),
        ]
    ).lower()
    return any(term.strip().lower() in haystack for term in target_jobs if term.strip())


class NotificationService:
    """Matches stored jobs to user subscriptions, persists digests, and sends emails safely."""

    def __init__(
        self,
        *,
        job_repo: JobRepository,
        user_repo: UserRepository,
        sub_repo: SubscriptionRepository,
        email_provider: EmailProvider,
        crawler_service: Optional[CrawlerService] = None,
    ) -> None:
        self.job_repo = job_repo
        self.user_repo = user_repo
        self.sub_repo = sub_repo
        self.email_provider = email_provider
        self.crawler_service = crawler_service or CrawlerService(repository=job_repo)

    def select_eligible_jobs_for_user(self, user_id: str) -> list[dict[str, Any]]:
        """Select active, undelivered jobs matching a user's subscriptions.

        Uses discovery time (`first_seen_at` vs `subscribed_at`) and persisted delivery
        records (`notification_digest_jobs`), never employer `posted_at` alone.
        """
        subscriptions = self.sub_repo.list_subscriptions_for_user(user_id, active_only=True)
        if not subscriptions:
            return []

        delivered_keys = self.user_repo.list_delivered_job_keys(user_id)
        matched: list[dict[str, Any]] = []
        seen_in_selection: set[tuple[str, str]] = set()

        for sub in subscriptions:
            discovered_after = None if sub["include_existing_jobs"] else sub["subscribed_at"]
            jobs = self.job_repo.list_jobs(
                company_id=sub["company_id"],
                active_only=True,
                discovered_after=discovered_after,
                limit=500,
            )
            for job in jobs:
                key = (job["company_id"], job["unique_key"])
                if key in delivered_keys or key in seen_in_selection:
                    continue
                if not job_matches_target_roles(job, sub["target_jobs"]):
                    continue
                seen_in_selection.add(key)
                matched.append(job)

        matched.sort(key=lambda j: (j["company_id"], j["first_seen_at"], j["unique_key"]))
        return matched

    def send_digest_for_user(
        self,
        *,
        user_id: str,
        digest_key: Optional[str] = None,
    ) -> DigestDeliveryResult:
        """Prepare, persist, and deliver a user's digest idempotently."""
        user = self.user_repo.get_user(user_id)
        if user is None:
            raise ValueError(f"User not found: {user_id}")

        resolved_key = digest_key or default_digest_key()
        digest_id = make_digest_id(user_id, resolved_key)

        existing = self.user_repo.get_digest(digest_id)
        if existing is not None:
            if existing["status"] == "sent":
                jobs = self._hydrate_digest_jobs(existing["included_jobs"])
                return DigestDeliveryResult(
                    digest_id=digest_id,
                    user_id=user["id"],
                    email=user["email"],
                    scheduled_for=existing["scheduled_for"],
                    status="skipped_already_sent",
                    job_count=len(jobs),
                    sent_at=existing.get("sent_at"),
                    provider_message_id=existing.get("provider_message_id"),
                    jobs=jobs,
                )
            if existing["status"] == "ambiguous":
                jobs = self._hydrate_digest_jobs(existing["included_jobs"])
                return DigestDeliveryResult(
                    digest_id=digest_id,
                    user_id=user["id"],
                    email=user["email"],
                    scheduled_for=existing["scheduled_for"],
                    status="skipped_ambiguous",
                    job_count=len(jobs),
                    provider_message_id=existing.get("provider_message_id"),
                    error_message=existing.get("error_message"),
                    jobs=jobs,
                )
            # Retry pending/failed digest using its exact previously persisted job selection.
            jobs = self._hydrate_digest_jobs(existing["included_jobs"])
            return self._deliver_persisted_digest(user=user, digest=existing, jobs=jobs)

        matched_rows = self.select_eligible_jobs_for_user(user_id)
        if not matched_rows:
            return DigestDeliveryResult(
                digest_id=digest_id,
                user_id=user["id"],
                email=user["email"],
                scheduled_for=resolved_key,
                status="no_new_jobs",
                job_count=0,
                jobs=[],
            )

        job_refs = [(j["company_id"], j["unique_key"]) for j in matched_rows]
        _, digest = self.user_repo.create_or_get_digest(
            digest_id=digest_id,
            user_id=user_id,
            scheduled_for=resolved_key,
            job_refs=job_refs,
        )
        jobs = [self._to_digest_job_item(j) for j in matched_rows]
        return self._deliver_persisted_digest(user=user, digest=digest, jobs=jobs)

    def send_digests(
        self,
        *,
        user_id: Optional[str] = None,
        digest_key: Optional[str] = None,
    ) -> list[DigestDeliveryResult]:
        if user_id:
            return [self.send_digest_for_user(user_id=user_id, digest_key=digest_key)]
        results: list[DigestDeliveryResult] = []
        for user in self.user_repo.iter_active_users():
            results.append(self.send_digest_for_user(user_id=user["id"], digest_key=digest_key))
        return results

    def retry_failed_digests(
        self,
        *,
        user_id: Optional[str] = None,
        digest_id: Optional[str] = None,
        limit: int = 50,
    ) -> list[DigestDeliveryResult]:
        """Retry failed digests using their stored digest_id and persisted included_jobs."""
        if digest_id:
            digest = self.user_repo.get_digest(digest_id)
            if digest is None:
                raise ValueError(f"Digest not found: {digest_id}")
            if digest["status"] != "failed":
                user = self.user_repo.get_user(digest["user_id"])
                jobs = self._hydrate_digest_jobs(digest["included_jobs"])
                return [
                    DigestDeliveryResult(
                        digest_id=digest["id"],
                        user_id=digest["user_id"],
                        email=user["email"] if user else "",
                        scheduled_for=digest["scheduled_for"],
                        status=f"skipped_{digest['status']}",
                        job_count=len(jobs),
                        provider_message_id=digest.get("provider_message_id"),
                        error_message=digest.get("error_message"),
                        jobs=jobs,
                    )
                ]
            digests = [digest]
        else:
            digests = self.user_repo.list_digests(user_id=user_id, status="failed", limit=limit)

        results: list[DigestDeliveryResult] = []
        for digest in digests:
            user = self.user_repo.get_user(digest["user_id"])
            if user is None:
                continue
            jobs = self._hydrate_digest_jobs(digest["included_jobs"])
            results.append(self._deliver_persisted_digest(user=user, digest=digest, jobs=jobs))
        return results

    def run_manual_pipeline(self, request: ManualPipelineRequest) -> ManualPipelineResponse:
        """Execute full manual flow: crawl -> extract -> store -> match subscriptions -> email."""
        digest_key = request.digest_key or default_digest_key()
        crawled_summaries: list[CompanyCrawlSummary] = []

        if request.crawl_companies:
            companies_to_crawl = self.sub_repo.list_companies_to_crawl()
            for item in companies_to_crawl:
                crawl_res = self.crawler_service.crawl_company(
                    CrawlRequest(
                        company_id=item["company_id"],
                        company_name=item["company_name"],
                        website=item["career_url"],
                        target_job=item["target_job"],
                        max_jobs=request.max_jobs_per_company,
                    )
                )
                crawled_summaries.append(
                    CompanyCrawlSummary(
                        company_id=item["company_id"],
                        company_name=item["company_name"],
                        career_url=item["career_url"],
                        subscriber_count=item["subscriber_count"],
                        target_job=item["target_job"],
                        crawl_status=crawl_res.status,
                        discovered_count=crawl_res.discovered_count,
                        created_count=crawl_res.created_count,
                        updated_count=crawl_res.updated_count,
                        unchanged_count=crawl_res.unchanged_count,
                    )
                )

        deliveries = self.send_digests(user_id=request.user_id, digest_key=digest_key)
        return ManualPipelineResponse(
            digest_key=digest_key,
            crawled_companies=crawled_summaries,
            deliveries=deliveries,
        )

    def _deliver_persisted_digest(
        self,
        *,
        user: dict[str, Any],
        digest: dict[str, Any],
        jobs: list[DigestJobItem],
    ) -> DigestDeliveryResult:
        digest_id = digest["id"]
        outbound = _render_digest_email(
            digest_id=digest_id,
            user=user,
            scheduled_for=digest["scheduled_for"],
            jobs=jobs,
        )

        try:
            send_result = self.email_provider.send(outbound)
        except UncertainDeliveryError as exc:
            self.user_repo.mark_digest_ambiguous(
                digest_id=digest_id,
                error_message=str(exc),
            )
            return DigestDeliveryResult(
                digest_id=digest_id,
                user_id=user["id"],
                email=user["email"],
                scheduled_for=digest["scheduled_for"],
                status="ambiguous",
                job_count=len(jobs),
                provider_name=getattr(self.email_provider, "name", None),
                error_message=str(exc),
                jobs=jobs,
            )
        except (EmailDeliveryError, Exception) as exc:
            self.user_repo.mark_digest_failed(
                digest_id=digest_id,
                error_message=str(exc),
            )
            return DigestDeliveryResult(
                digest_id=digest_id,
                user_id=user["id"],
                email=user["email"],
                scheduled_for=digest["scheduled_for"],
                status="failed",
                job_count=len(jobs),
                provider_name=getattr(self.email_provider, "name", None),
                error_message=str(exc),
                jobs=jobs,
            )

        # Provider accepted email. Now durably record success; if recording fails,
        # treat delivery outcome as ambiguous so we never blindly double-send.
        try:
            updated_digest = self.user_repo.mark_digest_sent(
                digest_id=digest_id,
                provider_message_id=send_result.provider_message_id,
            )
        except Exception as record_exc:
            err = (
                f"Email sent (provider_message_id={send_result.provider_message_id}) "
                f"but recording sent status failed: {record_exc}"
            )
            try:
                self.user_repo.mark_digest_ambiguous(
                    digest_id=digest_id,
                    provider_message_id=send_result.provider_message_id,
                    error_message=err,
                )
            except Exception:
                pass
            return DigestDeliveryResult(
                digest_id=digest_id,
                user_id=user["id"],
                email=user["email"],
                scheduled_for=digest["scheduled_for"],
                status="ambiguous",
                job_count=len(jobs),
                provider_name=send_result.provider_name,
                provider_message_id=send_result.provider_message_id,
                preview_path=send_result.preview_path,
                error_message=err,
                jobs=jobs,
            )

        return DigestDeliveryResult(
            digest_id=digest_id,
            user_id=user["id"],
            email=user["email"],
            scheduled_for=digest["scheduled_for"],
            status="sent",
            job_count=len(jobs),
            sent_at=updated_digest.get("sent_at") if updated_digest else None,
            provider_name=send_result.provider_name,
            provider_message_id=send_result.provider_message_id,
            preview_path=send_result.preview_path,
            jobs=jobs,
        )

    def _hydrate_digest_jobs(self, job_refs: list[dict[str, str]]) -> list[DigestJobItem]:
        items: list[DigestJobItem] = []
        for ref in job_refs:
            row = self.job_repo.get_job_by_unique_key(ref["company_id"], ref["job_unique_key"])
            if row is not None:
                items.append(self._to_digest_job_item(row))
        return items

    @staticmethod
    def _to_digest_job_item(row: dict[str, Any]) -> DigestJobItem:
        return DigestJobItem(
            company_id=row["company_id"],
            company_name=row["company_name"],
            target_job=row.get("target_job", []),
            unique_key=row["unique_key"],
            title=row["title"],
            location=row.get("location"),
            department=row.get("department"),
            posted_at=row.get("posted_at"),
            first_seen_at=row["first_seen_at"],
            canonical_url=row["canonical_url"],
        )


def _render_digest_email(
    *,
    digest_id: str,
    user: dict[str, Any],
    scheduled_for: str,
    jobs: list[DigestJobItem],
) -> OutboundEmail:
    greeting = user.get("display_name") or user["email"]
    subject = f"[JobAlerts] {len(jobs)} matching job(s) for {scheduled_for}"

    text_lines = [
        f"Hi {greeting},",
        "",
        f"Here are {len(jobs)} job posting(s) matching your subscriptions ({scheduled_for}):",
        "",
    ]
    html_items: list[str] = []

    for idx, job in enumerate(jobs, start=1):
        company_label = ", ".join(job.company_name)
        loc = job.location or "N/A"
        dept = job.department or "N/A"
        text_lines.append(
            f"{idx}. [{company_label}] {job.title} | {loc} | {dept} | {job.canonical_url}"
        )
        html_items.append(
            "<li>"
            f"<strong>[{html.escape(company_label)}]</strong> "
            f"<a href=\"{html.escape(job.canonical_url)}\">{html.escape(job.title)}</a> "
            f"&mdash; {html.escape(loc)} ({html.escape(dept)})"
            "</li>"
        )

    text_lines.extend(["", f"Digest ID: {digest_id}"])
    html_body = (
        f"<html><body>"
        f"<p>Hi {html.escape(greeting)},</p>"
        f"<p>Here are <strong>{len(jobs)}</strong> job posting(s) matching your subscriptions "
        f"({html.escape(scheduled_for)}):</p>"
        f"<ol>{''.join(html_items)}</ol>"
        f"<p style='color:#666;font-size:12px;'>Digest ID: {html.escape(digest_id)}</p>"
        f"</body></html>"
    )

    return OutboundEmail(
        digest_id=digest_id,
        to_email=user["email"],
        subject=subject,
        text_body="\n".join(text_lines),
        html_body=html_body,
    )
