"""Pydantic models for crawler requests, extracted jobs, and API responses."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from databases.jobs.repository import normalize_string_list, to_unix_timestamp


class CrawlRequest(BaseModel):
    """Input payload for triggering a company career website crawl."""

    model_config = ConfigDict(populate_by_name=True)

    company_name: list[str] = Field(
        ...,
        validation_alias=AliasChoices("company_name", "company", "name"),
        description="Company name(s) as a list (also accepts a single string and normalizes it to a list).",
    )
    website: str = Field(
        ...,
        min_length=4,
        max_length=2048,
        validation_alias=AliasChoices("website", "career_url", "url"),
        description="Company career page or ATS board URL.",
    )
    target_job: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("target_job", "target_jobs"),
        description="Target job role(s) as a list (also accepts a single string and normalizes it to a list).",
    )
    company_id: Optional[str] = Field(
        default=None,
        max_length=120,
        description="Optional stable company identifier; derived from first company_name if omitted.",
    )
    max_jobs: Optional[int] = Field(
        default=None,
        ge=1,
        le=500,
        description=(
            "Optional cap on jobs processed for this run. Note: capping a crawl marks it "
            "'partial' so existing listings are never mistakenly deactivated."
        ),
    )
    use_llm: bool = Field(
        default=False,
        description="Allow external LLM API fallback when deterministic parsing cannot extract a listing.",
    )
    run_id: Optional[str] = Field(default=None, max_length=36)
    blueprint_version: Optional[int] = Field(default=None, ge=1)
    batch_number: int = Field(default=0, ge=0)
    expected_checkpoint: Optional[dict[str, Any]] = None
    partial_retry: int = Field(default=0, ge=0, le=2)
    batch_page_limit: Optional[int] = Field(default=None, ge=1, le=100)
    discover_blueprint: bool = Field(
        default=False,
        description="Enable V6 Blueprint Discovery and automatic repair when no active blueprint exists or active extraction fails.",
    )
    reconcile: bool = Field(
        default=False,
        description="Commit verified staged crawl results into the Job DB and Career Site metadata via V6 Job Reconciliation.",
    )

    @field_validator("company_name", mode="before")
    @classmethod
    def _clean_company_name(cls, value: Any) -> list[str]:
        normalized = normalize_string_list(value)
        if not normalized:
            raise ValueError("company_name must contain at least one non-empty name")
        return normalized

    @field_validator("target_job", mode="before")
    @classmethod
    def _clean_target_job(cls, value: Any) -> list[str]:
        return normalize_string_list(value)

    @field_validator("website")
    @classmethod
    def _clean_website(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned.startswith(("http://", "https://")):
            cleaned = f"https://{cleaned}"
        return cleaned


class ExtractedJob(BaseModel):
    """Validated structured job listing fields before saving to the Job DB."""

    title: str = Field(..., min_length=2, max_length=300)
    canonical_url: str = Field(..., min_length=8, max_length=2048)
    source_job_id: Optional[str] = Field(default=None, max_length=200)
    locations: list[str] = Field(default_factory=list)
    qualifications: Optional[str] = None
    location: Optional[str] = Field(default=None, max_length=300)
    department: Optional[str] = Field(default=None, max_length=200)
    employment_type: Optional[str] = Field(default=None, max_length=100)
    posted_at: Optional[int] = Field(default=None, description="Employer posting time as Unix epoch seconds.")
    description_snippet: Optional[str] = Field(default=None, max_length=2000)
    details: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _normalize_listing(cls, data):
        if not isinstance(data, dict):
            return data
        data = dict(data)
        locations = data.get("locations") or data.get("location") or []
        if isinstance(locations, str):
            locations = locations.split(" | ")
        if isinstance(locations, dict):
            locations = [locations]
        if not isinstance(locations, list):
            raise ValueError("Invalid listing locations")
        names = []
        for item in locations:
            if isinstance(item, dict):
                item = item.get("name") or item.get("location") or item.get("label") or item.get("city")
            if isinstance(item, str) and item.strip():
                names.append(item.strip())
        data["locations"] = list(dict.fromkeys(names))
        data["location"] = (" | ".join(data["locations"])[:300] or None)
        qualifications = data.get("qualifications")
        if isinstance(qualifications, list):
            data["qualifications"] = "\n".join(str(q).strip() for q in qualifications if q) or None
        return data

    @field_validator("posted_at", mode="before")
    @classmethod
    def _normalize_posted_at(cls, value: Any) -> Optional[int]:
        return to_unix_timestamp(value)

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if len(cleaned) < 2:
            raise ValueError("Job title is too short")
        return cleaned

    @field_validator("canonical_url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned.startswith(("http://", "https://")):
            raise ValueError("canonical_url must start with http:// or https://")
        return cleaned

    @field_validator("location", "department", "employment_type", "source_job_id")
    @classmethod
    def _clean_optional_text(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = " ".join(str(value).split())
        return cleaned or None


class JobRecord(BaseModel):
    """Persisted job record returned by the API (all timestamps are Unix epoch seconds)."""

    id: int
    company_id: str
    company_name: list[str]
    target_job: list[str] = Field(default_factory=list)
    unique_key: str
    source_job_id: Optional[str] = None
    canonical_url: str
    title: str
    locations: list[str] = Field(default_factory=list)
    qualifications: Optional[str] = None
    location: Optional[str] = None
    department: Optional[str] = None
    employment_type: Optional[str] = None
    description_snippet: Optional[str] = None
    details: dict[str, Any] = Field(default_factory=dict)
    extraction_method: str
    is_active: bool
    posted_at: Optional[int] = None
    first_seen_at: int
    last_seen_at: int
    content_updated_at: int
    last_crawl_run_id: Optional[str] = None


class CrawlResponse(BaseModel):
    """Summary and job listings returned after a crawl request."""

    crawl_run_id: str
    status: str
    needs_human_review: bool = False
    staged_jobs: list[dict[str, Any]] = Field(default_factory=list)
    source_evidence: dict[str, Any] = Field(default_factory=dict)
    reported_total: int | None = None
    paging_controls: dict[str, Any] = Field(default_factory=dict)
    blueprint_version: int | None = None
    batch_number: int = 0
    pages_fetched: int = 0
    stop_reason: str | None = None
    verification_outcome: str | None = None
    verification_reason: str | None = None
    verification_reasons: list[str] = Field(default_factory=list)
    blueprint_discovered: bool = False
    blueprint_repaired: bool = False
    discovery_attempts: int = 0
    reconciled: bool = False
    continuation_queued: bool = False
    next_request: dict[str, Any] | None = None
    deduplicated: bool = False
    company_id: str
    company_name: list[str]
    target_job: list[str] = Field(default_factory=list)
    career_url: str
    strategy_used: Optional[str] = None
    discovered_count: int
    created_count: int
    updated_count: int
    unchanged_count: int
    deactivated_count: int
    extraction_failed_count: int
    error_message: Optional[str] = None
    jobs: list[JobRecord] = Field(default_factory=list)


class RetryExtractionsRequest(BaseModel):
    company_id: Optional[str] = None
    use_llm: bool = False
    limit: int = Field(default=50, ge=1, le=200)


class RetryExtractionsResponse(BaseModel):
    attempted: int
    succeeded: int
    still_failed: int
    errors: list[str] = Field(default_factory=list)
