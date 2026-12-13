"""URL normalization, hashing, and HTML cleaning utilities."""

from __future__ import annotations

import hashlib
import re
from typing import Optional
from urllib.parse import urlparse

from databases.normalization import (
    TRACKING_QUERY_PARAMS,
    clean_url_for_storage,
    normalize_url_key,
)

from bs4 import BeautifulSoup


def slugify_company(company_name: str, website: Optional[str] = None) -> str:
    """Derive a stable lowercase identifier for a company."""
    slug = re.sub(r"[^a-z0-9]+", "-", company_name.strip().lower()).strip("-")
    if slug:
        return slug[:80]
    if website:
        host = urlparse(website).netloc.lower().replace("www.", "")
        slug = re.sub(r"[^a-z0-9]+", "-", host).strip("-")
        if slug:
            return slug[:80]
    return "unknown-company"


def normalize_url(url: str, base_url: Optional[str] = None) -> str:
    """Resolve relative links and normalize URLs via shared normalization rules."""
    return clean_url_for_storage(url, base_url=base_url)


def compute_content_hash(content: str) -> str:
    """Compute SHA-256 hash of normalized text/JSON content."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def clean_html_to_text(html: str, max_len: int = 1200) -> str:
    """Extract readable plain text snippet from HTML."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = " ".join(soup.get_text(" ").split())
    if len(text) > max_len:
        return text[: max_len - 3].rstrip() + "..."
    return text
