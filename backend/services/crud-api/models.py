"""Pydantic request/response models with strict input validation for the CRUD API (V2 Step 4)."""

from __future__ import annotations

import re
from typing import Any, Literal, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from databases.jobs.repository import normalize_string_list


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,119}$")


def _validate_email(value: str) -> str:
    cleaned = value.strip().lower()
    if not EMAIL_RE.match(cleaned):
        raise ValueError("Invalid email address format")
    return cleaned


def _validate_timezone(value: str) -> str:
    cleaned = value.strip()
    try:
        ZoneInfo(cleaned)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown IANA timezone: {cleaned}") from exc
    return cleaned


def _validate_career_url(value: str) -> str:
    cleaned = value.strip()
    parsed = urlparse(cleaned)
    host = parsed.hostname or ""
    if (
        parsed.scheme not in ("http", "https")
        or parsed.username is not None
        or parsed.port == 0
        or "." not in host
        or any(not label or label.startswith("-") or label.endswith("-")
               or not label.replace("-", "").isalnum() for label in host.split("."))
        or any(char.isspace() or char == "\\" for char in cleaned)
    ):
        raise ValueError("career_url must be a valid http:// or https:// URL with a domain")
    return cleaned


# --- Users ---

class UserCreate(BaseModel):
    followed_company_ids: list[str] = Field(default_factory=list)
    target_titles: list[str] = Field(default_factory=list)
    locations: list[str] = Field(default_factory=list)
    email: str = Field(..., max_length=320)
    display_name: Optional[str] = Field(default=None, max_length=200)
    user_id: Optional[str] = Field(default=None, max_length=64)
    timezone: str = Field(default="America/New_York", max_length=64)
    digest_hour: int = Field(default=10, ge=0, le=23)
    new_subscriber_policy: Literal["only_new", "include_existing"] = "only_new"

    @field_validator("email")
    @classmethod
    def _check_email(cls, value: str) -> str:
        return _validate_email(value)

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, value: str) -> str:
        return _validate_timezone(value)

    @field_validator("user_id")
    @classmethod
    def _check_user_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not SLUG_RE.match(cleaned):
            raise ValueError("user_id must be 2-64 chars of lowercase letters, digits, '_' or '-'")
        return cleaned


class UserUpdate(BaseModel):
    followed_company_ids: Optional[list[str]] = None
    target_titles: Optional[list[str]] = None
    locations: Optional[list[str]] = None
    email: Optional[str] = Field(default=None, max_length=320)
    display_name: Optional[str] = Field(default=None, max_length=200)
    timezone: Optional[str] = Field(default=None, max_length=64)
    digest_hour: Optional[int] = Field(default=None, ge=0, le=23)
    new_subscriber_policy: Optional[Literal["only_new", "include_existing"]] = None
    is_active: Optional[bool] = None

    @field_validator("email")
    @classmethod
    def _check_email(cls, value: Optional[str]) -> Optional[str]:
        return _validate_email(value) if value is not None else None

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, value: Optional[str]) -> Optional[str]:
        return _validate_timezone(value) if value is not None else None


class UserOut(BaseModel):
    followed_company_ids: list[str] = Field(default_factory=list)
    target_titles: list[str] = Field(default_factory=list)
    locations: list[str] = Field(default_factory=list)
    id: str
    email: str
    display_name: Optional[str] = None
    timezone: str
    digest_hour: int
    new_subscriber_policy: str
    is_active: bool
    last_notified_at: Optional[int] = None
    created_at: int
    updated_at: int


# --- Companies ---

class CompanyCreate(BaseModel):
    human_review_needed: bool = False
    model_config = ConfigDict(populate_by_name=True)

    company_id: Optional[str] = Field(
        default=None,
        max_length=120,
        validation_alias=AliasChoices("company_id", "id"),
    )
    name: str = Field(
        ...,
        min_length=1,
        max_length=200,
        validation_alias=AliasChoices("name", "company_name"),
    )
    career_url: str = Field(
        ...,
        min_length=8,
        max_length=2048,
        validation_alias=AliasChoices("career_url", "website_url", "website", "url"),
    )

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Company name cannot be empty")
        return cleaned

    @field_validator("career_url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        return _validate_career_url(value)

    @field_validator("company_id")
    @classmethod
    def _check_company_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if not SLUG_RE.match(cleaned):
            raise ValueError("company_id must be 2-120 chars of lowercase letters, digits, '_' or '-'")
        return cleaned


class CompanyUpdate(BaseModel):
    human_review_needed: Optional[bool] = None
    model_config = ConfigDict(populate_by_name=True)

    name: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=200,
        validation_alias=AliasChoices("name", "company_name"),
    )
    career_url: Optional[str] = Field(
        default=None,
        min_length=8,
        max_length=2048,
        validation_alias=AliasChoices("career_url", "website_url", "website", "url"),
    )
    is_active: Optional[bool] = None

    @field_validator("career_url")
    @classmethod
    def _check_url(cls, value: Optional[str]) -> Optional[str]:
        return _validate_career_url(value) if value is not None else None


class CompanyOut(BaseModel):
    human_review_needed: bool
    id: str
    name: str
    career_url: str
    is_active: bool
    created_at: int
    updated_at: int


# --- Subscriptions ---

class SubscriptionCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    user_id: str = Field(..., min_length=1, max_length=64)
    company_id: str = Field(..., min_length=1, max_length=120)
    target_jobs: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("target_jobs", "target_job"),
    )
    target_locations: list[str] = Field(
        default_factory=list, validation_alias=AliasChoices("target_locations", "locations")
    )
    include_existing_jobs: Optional[bool] = Field(
        default=None,
        description="Defaults to the user's new_subscriber_policy if omitted.",
    )

    @field_validator("target_jobs", "target_locations", mode="before")
    @classmethod
    def _clean_targets(cls, value: Any) -> list[str]:
        return normalize_string_list(value)


class SubscriptionUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    target_jobs: Optional[list[str]] = Field(
        default=None,
        validation_alias=AliasChoices("target_jobs", "target_job"),
    )
    target_locations: Optional[list[str]] = Field(
        default=None, validation_alias=AliasChoices("target_locations", "locations")
    )
    include_existing_jobs: Optional[bool] = None
    is_active: Optional[bool] = None

    @field_validator("target_jobs", "target_locations", mode="before")
    @classmethod
    def _clean_targets(cls, value: Any) -> Optional[list[str]]:
        if value is None:
            return None
        return normalize_string_list(value)


class SubscriptionOut(BaseModel):
    id: str
    user_id: str
    company_id: str
    company_name: Optional[str] = None
    career_url: Optional[str] = None
    target_jobs: list[str] = Field(default_factory=list)
    target_locations: list[str] = Field(default_factory=list)
    include_existing_jobs: bool
    is_active: bool
    subscribed_at: int
    updated_at: int
