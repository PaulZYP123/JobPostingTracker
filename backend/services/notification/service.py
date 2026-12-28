"""Notification matching, digest persistence, delivery, and retry orchestration (V2 Step 3)."""

from __future__ import annotations

import hashlib
import html
import os
import time
from datetime import datetime, timezone
from typing import Any, Optional

from databases.jobs.repository import JobRepository
from databases.normalization import company_names_match, locations_match
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.crawler.models import CrawlRequest
from services.crawler.service import CrawlerService

from .unsubscribe import unsubscribe_url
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
    identifier = f"digest:{user_id}:{digest_key}"
    # Both digest tables store IDs in VARCHAR(64), including for 64-character user IDs.
    return identifier if len(identifier) <= 64 else hashlib.sha256(identifier.encode()).hexdigest()


def _employment_type(value: Optional[str]) -> str:
    key = "".join(c for c in (value or "").casefold() if c.isalnum())
    return "intern" if key in {"coop", "intern", "internship"} else key


def _matches(value: Optional[str], preferences: list[str]) -> bool:
    """An empty filter accepts all values, including a missing job location."""
    normalized = " ".join((value or "").casefold().split())
    return not preferences or any(" ".join(term.casefold().split()) in normalized for term in preferences)


def _company_matches(job: dict[str, Any], sub: dict[str, Any]) -> bool:
    if (job.get("company_id") or "").strip().lower() == (sub.get("company_id") or "").strip().lower():
        return True
    sub_name = sub.get("company_name")
    if sub_name:
        for jname in job.get("company_name") or []:
            if company_names_match(jname, sub_name):
                return True
    return False


def _matches_subscription(job: dict[str, Any], sub: dict[str, Any]) -> bool:
    return (
        _company_matches(job, sub)
        and _matches(job["title"], sub["target_jobs"])
        and any(locations_match(location, sub.get("target_locations", []))
                for location in job.get("locations") or [job.get("location")])
    )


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
        legacy_matching: bool = False,
        job_page_size: Optional[int] = None,
    ) -> None:
        self.job_repo = job_repo
        self.user_repo = user_repo
        self.sub_repo = sub_repo
        self.email_provider = email_provider
        # Keep the legacy local outbox available without public link configuration.
        self.legacy_matching = legacy_matching
        self.include_unsubscribe = bool(os.getenv("EMAIL_UNSUBSCRIBE_URL") or os.getenv("EMAIL_UNSUBSCRIBE_SECRET")
                       or getattr(email_provider, "name", None) in ("smtp", "resend"))
        self.crawler_service = crawler_service or CrawlerService(repository=job_repo, sub_repo=sub_repo)
        resolved_page_size = (
            int(job_page_size)
            if job_page_size is not None
            else int(os.getenv("DIGEST_JOB_PAGE_SIZE", "200"))
        )
        if resolved_page_size < 1:
            raise ValueError("job_page_size must be positive")
        self.job_page_size = resolved_page_size
        self.last_selection_metrics: dict[str, Any] = {}

    def select_eligible_jobs_for_user(self, user_id: str) -> list[dict[str, Any]]:
        """Select active, undelivered jobs matching a user's subscriptions.

        V6 uses employer posting timestamps and excludes previously delivered jobs.
        """
        subscriptions = self.sub_repo.list_subscriptions_for_user(user_id, active_only=True)
        if not subscriptions:
            return []

        user = self.user_repo.get_user(user_id)
        if not user or not user["is_active"] or not user["notification_turned_on"]:
            return []
        started = time.perf_counter()
        now = int(time.time())
        cutoff = user["last_notified_at"]
        employment_types = {_employment_type(value) for value in user.get("target_employment_type", [])}
        delivered_keys = self.user_repo.list_delivered_job_keys(user_id)
        matched: list[dict[str, Any]] = []
        seen_in_selection: set[tuple[str, str]] = set()
        rows_scanned = 0
        pages_fetched = 0

        for sub in subscriptions:
            # Existing per-company filters take precedence over profile defaults.
            sub = {
                **sub,
                "target_jobs": sub["target_jobs"] or user["target_titles"],
                "target_locations": sub.get("target_locations") or user["locations"],
            }
            company_rows = 0
            for job in self.job_repo.iter_active_jobs(
                sub["company_id"], page_size=self.job_page_size
            ):
                company_rows += 1
                rows_scanned += 1
                key = (job["company_id"], job["unique_key"])
                if key in delivered_keys or key in seen_in_selection:
                    continue
                if not self.legacy_matching:
                    posted = job.get("posted_at")
                    if posted is None or posted > now:
                        continue
                    if (cutoff is None and posted < now - 30 * 86400) or (cutoff is not None and posted <= cutoff):
                        continue
                if employment_types and _employment_type(job.get("employment_type")) not in employment_types:
                    continue
                if not _matches_subscription(job, sub):
                    continue
                seen_in_selection.add(key)
                matched.append(job)
            pages_fetched += (company_rows // self.job_page_size) + 1

        matched.sort(key=lambda j: (j["company_id"], j["first_seen_at"], j["unique_key"]))
        self.last_selection_metrics = {
            "user_id": user_id,
            "subscriptions": len(subscriptions),
            "page_size": self.job_page_size,
            "pages_fetched": pages_fetched,
            "rows_scanned": rows_scanned,
            "rows_matched": len(matched),
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }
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
        # A stored acceptance receipt needs only bookkeeping, even after opt-out.
        if (not self.legacy_matching and existing and existing["status"] == "ambiguous"
                and existing.get("provider_message_id") and existing.get("sent_at") is not None):
            existing = self.user_repo.mark_digest_sent(
                digest_id=digest_id, provider_message_id=existing["provider_message_id"],
                sent_at=existing["sent_at"],
            )
        if not user["is_active"] or not user.get("notification_turned_on", True):
            return self._empty_digest(user, digest_id, resolved_key)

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
            return self._retry_digest(user, existing)

        matched_rows = self.select_eligible_jobs_for_user(user_id)
        if not matched_rows:
            return self._empty_digest(user, digest_id, resolved_key)

        job_refs = [(j["company_id"], j["unique_key"]) for j in matched_rows]
        created, digest = self.user_repo.create_or_get_digest(
            digest_id=digest_id,
            user_id=user_id,
            scheduled_for=resolved_key,
            job_refs=job_refs,
        )
        if not created:
            # Another worker persisted this slot after we checked. Leave delivery to it.
            return DigestDeliveryResult(
                digest_id=digest_id,
                user_id=user_id,
                email=user["email"],
                scheduled_for=resolved_key,
                status="skipped_already_sent" if digest["status"] == "sent" else "no_new_jobs",
                job_count=0,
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
            results.append(self._retry_digest(user, digest))
        return results

    def _retry_digest(self, user: dict[str, Any], digest: dict[str, Any]) -> DigestDeliveryResult:
        """Only retry original jobs still eligible and not sent in another window."""
        refs = {(row["company_id"], row["job_unique_key"]) for row in digest["included_jobs"]}
        jobs = [
            self._to_digest_job_item(job)
            for job in self.select_eligible_jobs_for_user(user["id"])
            if (job["company_id"], job["unique_key"]) in refs
        ]
        if not jobs or not user["is_active"] or not user.get("notification_turned_on", True):
            return self._empty_digest(user, digest["id"], digest["scheduled_for"])

        dropped = refs - {(job.company_id, job.unique_key) for job in jobs}
        if dropped:
            self.user_repo.remove_unsent_digest_jobs(digest["id"], dropped)
        return self._deliver_persisted_digest(user=user, digest=digest, jobs=jobs)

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
                        discover_blueprint=self.job_repo.config.is_postgres,
                        reconcile=self.job_repo.config.is_postgres,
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

    @staticmethod
    def _empty_digest(user: dict[str, Any], digest_id: str, scheduled_for: str) -> DigestDeliveryResult:
        return DigestDeliveryResult(
            digest_id=digest_id,
            user_id=user["id"],
            email=user["email"],
            scheduled_for=scheduled_for,
            status="no_new_jobs",
            job_count=0,
        )

    def _deliver_persisted_digest(
        self,
        *,
        user: dict[str, Any],
        digest: dict[str, Any],
        jobs: list[DigestJobItem],
    ) -> DigestDeliveryResult:
        digest_id = digest["id"]
        if not jobs or not user["is_active"] or not user.get("notification_turned_on", True):
            return self._empty_digest(user, digest_id, digest["scheduled_for"])
        outbound = _render_digest_email(
            digest_id=digest_id,
            user=user,
            scheduled_for=digest["scheduled_for"],
            jobs=jobs,
            unsubscribe=unsubscribe_url(user, digest["created_at"]) if self.include_unsubscribe else None,
        )
        current = self.user_repo.get_user(user["id"])
        if (not current or not current["is_active"] or not current["notification_turned_on"]
                or current["email"] != outbound.to_email):
            return self._empty_digest(user, digest_id, digest["scheduled_for"])

        if getattr(self.email_provider, "name", None) == "smtp":
            if not self.user_repo.reserve_smtp_delivery(digest_id):
                return self.send_digest_for_user(user_id=user["id"], digest_key=digest["scheduled_for"])
        try:
            send_result = self.email_provider.send(outbound)
            accepted_at = getattr(send_result, "accepted_at", None) or int(time.time())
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
                sent_at=accepted_at,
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
                    accepted_at=accepted_at,
                    error_message=err,
                )
            except Exception:
                pass
            return DigestDeliveryResult(
                digest_id=digest_id,
                user_id=user["id"],
                email=user["email"],
                scheduled_for=digest["scheduled_for"],
                status="failed" if not self.legacy_matching else "ambiguous",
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
            location=" | ".join(row.get("locations") or []) or row.get("location"),
            locations=row.get("locations") or (row["location"].split(" | ") if row.get("location") else []),
            qualifications=row.get("qualifications"),
            department=row.get("department"),
            employment_type=row.get("employment_type"),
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
    unsubscribe: Optional[str] = None,
) -> OutboundEmail:
    greeting = user.get("display_name") or user["email"]
    subject = f"[JobAlerts] {len(jobs)} matching job(s) for {scheduled_for}"

    text_lines = [
        f"Hi {greeting},",
        "",
        f"Here are {len(jobs)} job posting(s) matching your subscriptions ({scheduled_for}):",
        "",
    ]
    groups: dict[str, list[DigestJobItem]] = {}
    for job in jobs:
        groups.setdefault(job.company_id, []).append(job)

    sections = [f"<p>Hi {html.escape(greeting)},</p>", f"<p>{len(jobs)} matching jobs</p>"]
    for company_id, listings in groups.items():
        label = ", ".join(listings[0].company_name) or company_id
        text_lines.append(label)
        sections.append(f"<details open><summary>{html.escape(label)}</summary><ul>")
        for job in listings:
            info = f"{job.location or 'Location unspecified'} | {job.employment_type or 'Type unspecified'}"
            text_lines.append(f"- {job.title} | {info} | {job.canonical_url}")
            sections.append(
                f'<li><a href="{html.escape(job.canonical_url)}">{html.escape(job.title)}</a>'
                f' &mdash; {html.escape(info)}</li>'
            )
        sections.append("</ul></details>")
        text_lines.append("")
    if unsubscribe:
        text_lines.append(f"Unsubscribe: {unsubscribe}")
        sections.append(f'<a style="display:inline-block;padding:10px;border:1px solid" '
                        f'href="{html.escape(unsubscribe)}">Unsubscribe</a>')
    text_lines.append(f"Digest ID: {digest_id}")
    html_body = "<html><body>" + "".join(sections) + "</body></html>"

    return OutboundEmail(
        digest_id=digest_id,
        to_email=user["email"],
        subject=subject,
        text_body="\n".join(text_lines),
        html_body=html_body,
    )
