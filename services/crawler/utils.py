"""URL normalization, hashing, and HTML cleaning utilities."""

from __future__ import annotations

import hashlib
import re
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup


TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "gh_src",
    "lever-source",
    "lever-origin",
    "ref",
    "source",
    "fbclid",
    "gclid",
}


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
    """Resolve relative links and normalize URLs for deterministic deduplication."""
    raw = urljoin(base_url, url.strip()) if base_url else url.strip()
    parsed = urlparse(raw)

    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    if netloc.endswith(":80") and scheme == "http":
        netloc = netloc[:-3]
    elif netloc.endswith(":443") and scheme == "https":
        netloc = netloc[:-4]

    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path != "/" and path.endswith("/"):
        path = path[:-1]

    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_QUERY_PARAMS
    ]
    query_pairs.sort()
    query = urlencode(query_pairs)

    return urlunparse((scheme, netloc, path, "", query, ""))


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
