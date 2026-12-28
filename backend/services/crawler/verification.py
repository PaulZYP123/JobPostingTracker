"""Pure crawl result verification (V6 Task 5). Performs zero database or inventory writes."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Optional, Sequence

import httpx

from services.site_access import UnsafeDestination, validate_url
from .extractors import detect_ats_from_url
from .utils import normalize_url_key

VerificationOutcome = Literal["COMPLETE", "PARTIAL", "CONFIRMED_EMPTY", "INVALID"]

PLACEHOLDER_TITLES = frozenset({
    "apply", "apply now", "apply here", "view job", "view role",
    "view details", "job details", "job description", "learn more",
    "read more", "see more", "more info", "careers", "jobs",
    "open roles", "open positions", "join us", "search jobs",
})
WORKDAY_RESULT_CAP = 2000


@dataclass(frozen=True)
class VerificationResult:
    outcome: VerificationOutcome
    reason: str
    reasons: list[str] = field(default_factory=list)
    verified_jobs: list[dict[str, Any]] = field(default_factory=list)
    unique_count: int = 0
    duplicates_removed: int = 0
    reported_total: Optional[int] = None
    previous_job_count: Optional[int] = None
    stop_reason: Optional[str] = None


def _listing_board_slug(url: str) -> Optional[str]:
    detected = detect_ats_from_url(url)
    if detected:
        return detected[1]
    parsed = httpx.URL(url)
    if parsed.host == "jobs.smartrecruiters.com":
        segments = [seg for seg in parsed.path.split("/") if seg]
        if segments:
            return segments[0]
    return None


def _invalid(
    reason: str,
    *,
    reasons: Optional[list[str]] = None,
    reported_total: Optional[int] = None,
    previous_job_count: Optional[int] = None,
    stop_reason: Optional[str] = None,
) -> VerificationResult:
    all_reasons = list(reasons) if reasons else [reason]
    return VerificationResult(
        outcome="INVALID",
        reason=reason,
        reasons=all_reasons,
        verified_jobs=[],
        unique_count=0,
        duplicates_removed=0,
        reported_total=reported_total if type(reported_total) is int else None,
        previous_job_count=previous_job_count,
        stop_reason=stop_reason,
    )


def verify_crawl(
    staged_jobs: Sequence[dict[str, Any]],
    *,
    allowed_hosts: Sequence[str],
    source_evidence: dict[str, Any],
    reported_total: Any = None,
    paging_controls: Optional[dict[str, Any]] = None,
    stop_reason: Optional[str] = None,
    previous_job_count: Optional[int] = None,
    expected_board: Optional[str] = None,
    capped: bool = False,
    drop_ratio_threshold: float = 0.5,
    min_drop_baseline: int = 5,
) -> VerificationResult:
    """Validate staged crawl rows, coverage, totals, and baseline without writing inventory."""
    effective_stop = stop_reason or (source_evidence.get("pagination") or {}).get("stop_reason")
    allowed = {host.strip().lower() for host in allowed_hosts if isinstance(host, str) and host.strip()}

    if source_evidence.get("conflict"):
        return _invalid(source_evidence["conflict"], reported_total=reported_total,
                        previous_job_count=previous_job_count, stop_reason=effective_stop)

    # 1. Validate reported_total type & sign
    if reported_total is not None and (type(reported_total) is not int or reported_total < 0):
        return _invalid(
            f"invalid_reported_total: {reported_total!r}",
            reported_total=reported_total,
            previous_job_count=previous_job_count,
            stop_reason=effective_stop,
        )

    # 2. Check board identity when ATS board metadata is present
    source_board = source_evidence.get("board")
    if expected_board and source_board and str(source_board).lower() != expected_board.lower():
        return _invalid(
            f"wrong_board: expected {expected_board}, got {source_board}",
            reported_total=reported_total,
            previous_job_count=previous_job_count,
            stop_reason=effective_stop,
        )
    target_board = expected_board or (str(source_board) if source_board else None)
    is_ats = source_evidence.get("type") == "ats_api"

    # 3. Validate required fields, job URLs, board scope, deduplicate, and check consistency
    seen_by_url: dict[str, str] = {}
    unique_jobs: list[dict[str, Any]] = []
    duplicates_removed = 0

    for idx, row in enumerate(staged_jobs):
        if not isinstance(row, dict):
            return _invalid(
                f"invalid_row_type at index {idx}",
                reported_total=reported_total,
                previous_job_count=previous_job_count,
                stop_reason=effective_stop,
            )

        raw_title = row.get("title")
        if not isinstance(raw_title, str) or len(" ".join(raw_title.split())) < 2:
            return _invalid(
                f"missing_required_field: title at index {idx}",
                reported_total=reported_total,
                previous_job_count=previous_job_count,
                stop_reason=effective_stop,
            )
        norm_title = " ".join(raw_title.split())
        if norm_title.casefold() in PLACEHOLDER_TITLES:
            return _invalid(
                f"placeholder_job_title: {norm_title!r} at index {idx}",
                reported_total=reported_total,
                previous_job_count=previous_job_count,
                stop_reason=effective_stop,
            )

        raw_url = row.get("canonical_url")
        if not isinstance(raw_url, str) or not raw_url.strip():
            return _invalid(
                f"missing_required_field: canonical_url at index {idx}",
                reported_total=reported_total,
                previous_job_count=previous_job_count,
                stop_reason=effective_stop,
            )
        clean_url = raw_url.strip()
        try:
            validate_url(clean_url)
            parsed_host = (httpx.URL(clean_url).host or "").lower()
        except (UnsafeDestination, httpx.InvalidURL, ValueError):
            return _invalid(
                f"invalid_job_url: {clean_url}",
                reported_total=reported_total,
                previous_job_count=previous_job_count,
                stop_reason=effective_stop,
            )
        if allowed and parsed_host not in allowed:
            return _invalid(
                f"wrong_board_host: {parsed_host} outside allowed_hosts",
                reported_total=reported_total,
                previous_job_count=previous_job_count,
                stop_reason=effective_stop,
            )
        if is_ats and target_board:
            listing_slug = _listing_board_slug(clean_url)
            if listing_slug and listing_slug.lower() != target_board.lower():
                return _invalid(
                    f"wrong_board_listing: url board {listing_slug} != {target_board}",
                    reported_total=reported_total,
                    previous_job_count=previous_job_count,
                    stop_reason=effective_stop,
                )

        url_key = normalize_url_key(clean_url) or clean_url
        existing_title = seen_by_url.get(url_key)
        if existing_title is not None:
            if existing_title != norm_title:
                return _invalid(
                    f"conflicting_duplicate_data: {clean_url} has titles {existing_title!r} and {norm_title!r}",
                    reported_total=reported_total,
                    previous_job_count=previous_job_count,
                    stop_reason=effective_stop,
                )
            duplicates_removed += 1
            continue

        seen_by_url[url_key] = norm_title
        unique_jobs.append(row)

    unique_count = len(unique_jobs)
    empty_text = source_evidence.get("empty_text")
    has_empty_evidence = isinstance(empty_text, str) and bool(empty_text.strip())

    # 4. Contradictory empty evidence or conflicting total (< unique_count)
    if has_empty_evidence and unique_count > 0:
        return _invalid(
            "contradictory_empty_evidence: listings present alongside empty text",
            reported_total=reported_total,
            previous_job_count=previous_job_count,
            stop_reason=effective_stop,
        )
    if reported_total is not None and reported_total < unique_count:
        return _invalid(
            f"conflicting_total: reported {reported_total} < unique {unique_count}",
            reported_total=reported_total,
            previous_job_count=previous_job_count,
            stop_reason=effective_stop,
        )

    # 5. Zero jobs branch
    if unique_count == 0:
        if not has_empty_evidence:
            return _invalid(
                "unexplained_zero_results: no explicit empty-state evidence",
                reported_total=reported_total,
                previous_job_count=previous_job_count,
                stop_reason=effective_stop,
            )
        if reported_total not in (None, 0):
            return _invalid(
                f"contradictory_empty_evidence: reported_total={reported_total} with zero jobs",
                reported_total=reported_total,
                previous_job_count=previous_job_count,
                stop_reason=effective_stop,
            )
        if effective_stop not in (None, "exhausted"):
            return _invalid(
                f"incomplete_empty_crawl: {effective_stop}",
                reported_total=reported_total,
                previous_job_count=previous_job_count,
                stop_reason=effective_stop,
            )
        return VerificationResult(
            outcome="CONFIRMED_EMPTY",
            reason="confirmed_empty_evidence",
            reasons=["confirmed_empty_evidence"],
            verified_jobs=[],
            unique_count=0,
            duplicates_removed=duplicates_removed,
            reported_total=reported_total,
            previous_job_count=previous_job_count,
            stop_reason=effective_stop,
        )

    # 6. Non-empty valid rows: check pagination & coverage completeness
    partial_reasons: list[str] = []
    if effective_stop not in (None, "exhausted"):
        partial_reasons.append(f"pagination_{effective_stop}")
    if capped:
        partial_reasons.append("capped_by_max_jobs")
    if paging_controls and paging_controls.get("next") not in (None, ""):
        partial_reasons.append("more_pages_advertised")
    if reported_total is not None and reported_total > unique_count:
        partial_reasons.append(f"incomplete_total: {unique_count} of {reported_total}")
    if source_evidence.get("type") == "feed" and reported_total is None:
        partial_reasons.append("unproven_feed_coverage")
    if source_evidence.get("provider") == "workday" and reported_total == WORKDAY_RESULT_CAP:
        partial_reasons.append("workday_result_cap_2000")

    if partial_reasons:
        return VerificationResult(
            outcome="PARTIAL",
            reason=partial_reasons[0],
            reasons=partial_reasons,
            verified_jobs=unique_jobs,
            unique_count=unique_count,
            duplicates_removed=duplicates_removed,
            reported_total=reported_total,
            previous_job_count=previous_job_count,
            stop_reason=effective_stop,
        )

    # 7. Compare exhausted count against previous successful job count baseline
    if (
        previous_job_count is not None
        and previous_job_count >= min_drop_baseline
        and unique_count < previous_job_count * drop_ratio_threshold
    ):
        return _invalid(
            f"unexpected_count_drop: {unique_count} vs previous {previous_job_count}",
            reported_total=reported_total,
            previous_job_count=previous_job_count,
            stop_reason=effective_stop,
        )

    # 8. Board exhausted, totals match (where available), valid & consistent -> COMPLETE
    complete_reason = (
        "exhausted_matching_total"
        if reported_total is not None and reported_total == unique_count
        else "exhausted_board"
    )
    return VerificationResult(
        outcome="COMPLETE",
        reason=complete_reason,
        reasons=[complete_reason],
        verified_jobs=unique_jobs,
        unique_count=unique_count,
        duplicates_removed=duplicates_removed,
        reported_total=reported_total,
        previous_job_count=previous_job_count,
        stop_reason=effective_stop,
    )
