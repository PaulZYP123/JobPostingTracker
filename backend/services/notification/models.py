"""Pydantic models for Notification Service requests and responses (V2 Step 3)."""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class DigestJobItem(BaseModel):
    company_id: str
    company_name: list[str]
    target_job: list[str] = Field(default_factory=list)
    unique_key: str
    title: str
    location: Optional[str] = None
    locations: list[str] = Field(default_factory=list)
    qualifications: Optional[str] = None
    department: Optional[str] = None
    employment_type: Optional[str] = None
    posted_at: Optional[int] = None
    first_seen_at: int
    canonical_url: str


class DigestDeliveryResult(BaseModel):
    digest_id: str
    user_id: str
    email: str
    scheduled_for: str
    status: str  # sent | failed | ambiguous | skipped_already_sent | skipped_ambiguous | no_new_jobs
    job_count: int
    sent_at: Optional[int] = None
    provider_name: Optional[str] = None
    provider_message_id: Optional[str] = None
    preview_path: Optional[str] = None
    error_message: Optional[str] = None
    jobs: list[DigestJobItem] = Field(default_factory=list)


class SendDigestsRequest(BaseModel):
    user_id: Optional[str] = Field(
        default=None,
        description="Send digest for a specific user_id; if omitted, processes all active users.",
    )
    digest_key: Optional[str] = Field(
        default=None,
        description="Stable digest window identifier (e.g. '2026-12-06'). Defaults to current UTC date.",
    )


class RetryDigestsRequest(BaseModel):
    user_id: Optional[str] = None
    digest_id: Optional[str] = None
    limit: int = Field(default=50, ge=1, le=200)


class ManualPipelineRequest(BaseModel):
    crawl_companies: bool = Field(
        default=True,
        description="Run 1 crawl per followed company before matching and sending digests.",
    )
    user_id: Optional[str] = Field(
        default=None,
        description="Optional single user_id to notify; defaults to all active users.",
    )
    digest_key: Optional[str] = Field(
        default=None,
        description="Stable digest window identifier (e.g. '2026-12-06'). Defaults to current UTC date.",
    )
    max_jobs_per_company: Optional[int] = Field(
        default=None,
        ge=1,
        le=500,
        description="Optional cap per company crawl for quick manual demos.",
    )


class CompanyCrawlSummary(BaseModel):
    company_id: str
    company_name: list[str]
    career_url: str
    subscriber_count: int
    target_job: list[str]
    crawl_status: str
    discovered_count: int
    created_count: int
    updated_count: int
    unchanged_count: int


class ManualPipelineResponse(BaseModel):
    digest_key: str
    crawled_companies: list[CompanyCrawlSummary] = Field(default_factory=list)
    deliveries: list[DigestDeliveryResult] = Field(default_factory=list)
