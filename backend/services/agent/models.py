"""Strict request and result contracts for career site discovery."""

import re
from typing import Annotated
from urllib.parse import urlsplit

from typing import Any, Optional
from pydantic import AfterValidator, AliasChoices, BaseModel, ConfigDict, Field, HttpUrl, StringConstraints
from databases.normalization import clean_company_display_name


def _public_url(value: str) -> str:
    if "\\" in value or any(c.isspace() or not c.isprintable() for c in value):
        raise ValueError("Invalid URL")
    parts = urlsplit(value)
    if not parts.netloc or "@" in parts.netloc:
        raise ValueError("Expected an absolute URL without credentials")
    host = HttpUrl(value).host or ""
    if (
        not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
        or host.endswith((".localhost", ".local", ".internal"))
    ):
        raise ValueError("Expected a public website name")
    return value


SiteURL = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=2048),
    AfterValidator(_public_url),
]


class AgentModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ProposalRequest(AgentModel):
    company_name: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$"),
        AfterValidator(clean_company_display_name),
        Field(validation_alias=AliasChoices("company_name", "name")),
    ]


class VerificationRequest(ProposalRequest):
    candidate_url: SiteURL = Field(validation_alias=AliasChoices("candidate_url", "url"))


class Proposal(AgentModel):
    career_url: SiteURL | None


class Verification(AgentModel):
    verified: bool


class VerificationResponse(Verification):
    hint: str | None


class ErrorDetail(AgentModel):
    code: str
    message: str


class ErrorResponse(AgentModel):
    error: ErrorDetail


class ExistingSiteCheckRequest(AgentModel):
    company_name: Optional[
        Annotated[
            str,
            StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$"),
            AfterValidator(clean_company_display_name),
        ]
    ] = Field(default=None, validation_alias=AliasChoices("company_name", "name"))
    candidate_url: Optional[SiteURL] = Field(
        default=None, validation_alias=AliasChoices("candidate_url", "career_url", "url")
    )


class ExistingSiteCheckResponse(AgentModel):
    exists: bool
    matched_by: Optional[str] = None
    company: Optional[dict[str, Any]] = None
