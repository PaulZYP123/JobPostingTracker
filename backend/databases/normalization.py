"""Shared normalization rules for company names, locations, and URLs (V5 Task 12).

Used consistently across:
- CRUD (saving, duplicate checks, company search, user/subscription preferences)
- Company Discovery / Agent Service (existing-site checks, URL verification)
- Crawler (URL comparisons against stored postings, location display cleanup)
- Emailing / Notifications (company and location matching)

Design principles:
- Preserve readable display values on storage.
- Preserve distinct URL paths and meaningful query parameters.
- Keep similar distinct company names separate (e.g. "Acme" vs "Acme Labs").
- Keep same-name locations in different regions distinct (e.g. "London, UK" vs "London, ON, Canada").
- Account for records saved before normalization by normalizing both sides at compare/lookup time.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Optional, Sequence
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse


# --- Tracking parameters stripped during URL normalization (meaningful params preserved) ---
TRACKING_QUERY_PARAMS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "utm_id",
        "gh_src",
        "lever-source",
        "lever-origin",
        "ref",
        "referrer",
        "source",
        "fbclid",
        "gclid",
        "trk",
        "icid",
        "mc_cid",
        "mc_eid",
    }
)

_WORKDAY_HOST_RE = re.compile(r"[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com")
_WORKDAY_RECRUITING_RE = re.compile(r"wd\d+\.myworkdaysite\.com")
_WORKDAY_LOCALE_RE = re.compile(r"[a-z]{2,3}-[a-z]{2}", re.I)

_APOSTROPHE_TRANS = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u02bc": "'",
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2212": "-",
    }
)


def _strip_diacritics(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def _collapse_spaces(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split())


# ============================================================================
# 1. Company Name Normalization
# ============================================================================


def clean_company_display_name(name: str) -> str:
    """Keep display company names readable while trimming and collapsing whitespace."""
    return _collapse_spaces(name)


def normalize_company_name_key(name: Optional[str]) -> str:
    """Canonical comparison key for company names.

    Normalizes casing, whitespace, Unicode diacritics, dashes/apostrophes, and standalone ' & '.
    Intentionally does NOT strip words like 'Labs', 'Health', 'Group', or 'Inc' so similar
    distinct companies stay separate.
    """
    if not name:
        return ""
    cleaned = _collapse_spaces(name).translate(_APOSTROPHE_TRANS)
    cleaned = _strip_diacritics(cleaned).casefold()
    cleaned = re.sub(r"\s+&\s+", " and ", cleaned)
    return " ".join(cleaned.split())


def normalize_company_search_query(query: Optional[str]) -> str:
    """Normalize a user-entered company search query consistently."""
    if not query:
        return ""
    cleaned = _collapse_spaces(query).translate(_APOSTROPHE_TRANS)
    return cleaned


def company_names_match(left: Optional[str], right: Optional[str]) -> bool:
    lk = normalize_company_name_key(left)
    rk = normalize_company_name_key(right)
    return bool(lk and rk and lk == rk)


# ============================================================================
# 2. URL Normalization
# ============================================================================


def clean_url_for_storage(url: str, base_url: Optional[str] = None) -> str:
    """Resolve relative links and produce a readable, deterministic storage URL.

    Preserves distinct paths and meaningful query parameters while stripping fragments,
    default ports, duplicate slashes, trailing slashes (non-root), and tracking parameters.
    """
    raw = urljoin(base_url, url.strip()) if base_url else url.strip()
    parsed = urlparse(raw)

    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    if netloc.endswith(":80") and scheme == "http":
        netloc = netloc[:-3]
    elif netloc.endswith(":443") and scheme == "https":
        netloc = netloc[:-4]

    raw_path = parsed.path or ""
    if raw_path:
        path = re.sub(r"/{2,}", "/", raw_path)
        if path != "/" and path.endswith("/"):
            path = path[:-1]
    else:
        path = ""

    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_QUERY_PARAMS
    ]
    query_pairs.sort()
    query = urlencode(query_pairs)

    return urlunparse((scheme, netloc, path, "", query, ""))


def normalize_url_key(url: Optional[str], base_url: Optional[str] = None) -> str:
    """Canonical comparison key for matching equivalent career-site and posting URLs.

    Treats http/https, leading 'www.', trailing slashes, default ports, tracking query
    parameters, fragments, and Workday locale path prefixes as equivalent, while preserving
    distinct paths and meaningful query parameters (e.g. ?gh_jid=123 vs ?gh_jid=456).
    """
    if not url or not url.strip():
        return ""
    cleaned = clean_url_for_storage(url, base_url=base_url)
    parsed = urlparse(cleaned)

    scheme = "https" if parsed.scheme in ("http", "https", "") else parsed.scheme.lower()
    host = parsed.netloc.lower()
    if host.startswith("www.") and len(host) > 4:
        host = host[4:]

    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path[:-1]

    # Language-neutral Workday comparison (e.g. /en-US/External/job/123 == /External/job/123)
    hostname = parsed.hostname or ""
    if _WORKDAY_HOST_RE.fullmatch(hostname) or _WORKDAY_RECRUITING_RE.fullmatch(hostname):
        parts = path.split("/")
        if len(parts) > 1 and _WORKDAY_LOCALE_RE.fullmatch(parts[1]):
            path = "/" + "/".join(parts[2:]) if len(parts) > 2 else "/"

    return urlunparse((scheme, host, path, "", parsed.query, ""))


def urls_match(left: Optional[str], right: Optional[str]) -> bool:
    lk = normalize_url_key(left)
    rk = normalize_url_key(right)
    return bool(lk and rk and lk == rk)


# ============================================================================
# 3. Location Normalization & Region-Safe Matching
# ============================================================================

US_STATE_NAME_TO_CODE: dict[str, str] = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar",
    "california": "ca", "colorado": "co", "connecticut": "ct", "delaware": "de",
    "district of columbia": "dc", "florida": "fl", "georgia": "ga", "hawaii": "hi",
    "idaho": "id", "illinois": "il", "indiana": "in", "iowa": "ia",
    "kansas": "ks", "kentucky": "ky", "louisiana": "la", "maine": "me",
    "maryland": "md", "massachusetts": "ma", "michigan": "mi", "minnesota": "mn",
    "mississippi": "ms", "missouri": "mo", "montana": "mt", "nebraska": "ne",
    "nevada": "nv", "new hampshire": "nh", "new jersey": "nj", "new mexico": "nm",
    "new york": "ny", "north carolina": "nc", "north dakota": "nd", "ohio": "oh",
    "oklahoma": "ok", "oregon": "or", "pennsylvania": "pa", "rhode island": "ri",
    "south carolina": "sc", "south dakota": "sd", "tennessee": "tn", "texas": "tx",
    "utah": "ut", "vermont": "vt", "virginia": "va", "washington": "wa",
    "west virginia": "wv", "wisconsin": "wi", "wyoming": "wy",
}
US_STATE_CODES = frozenset(US_STATE_NAME_TO_CODE.values())

CA_PROVINCE_NAME_TO_CODE: dict[str, str] = {
    "alberta": "ab",
    "british columbia": "bc",
    "manitoba": "mb",
    "new brunswick": "nb",
    "newfoundland and labrador": "nl",
    "nova scotia": "ns",
    "ontario": "on",
    "prince edward island": "pe",
    "quebec": "qc",
    "saskatchewan": "sk",
}
CA_PROVINCE_CODES = frozenset(CA_PROVINCE_NAME_TO_CODE.values())

COUNTRY_ALIASES: dict[str, str] = {
    "us": "us", "u.s": "us", "u.s.": "us", "usa": "us", "u.s.a": "us", "u.s.a.": "us",
    "united states": "us", "united states of america": "us",
    "uk": "uk", "u.k": "uk", "u.k.": "uk", "gb": "uk", "gbr": "uk",
    "united kingdom": "uk", "great britain": "uk", "england": "uk", "scotland": "uk", "wales": "uk",
    "canada": "ca_country", "can": "ca_country",
    "france": "fr", "fr": "fr",
    "germany": "de", "deutschland": "de", "de": "de",
    "costa rica": "cr", "cr": "cr",
    "india": "in", "ind": "in",
    "israel": "il_country", "isr": "il_country",
    "ireland": "ie", "ie": "ie",
    "netherlands": "nl", "holland": "nl", "nl": "nl",
    "spain": "es", "espana": "es", "es": "es",
    "italy": "it", "italia": "it", "it": "it",
    "japan": "jp", "jp": "jp",
    "australia": "au", "aus": "au", "au": "au",
    "singapore": "sg", "sg": "sg",
    "mexico": "mx", "mx": "mx",
    "brazil": "br", "brasil": "br", "br": "br",
    "china": "cn", "cn": "cn",
    "poland": "pl", "pl": "pl",
    "switzerland": "ch", "ch": "ch",
    "sweden": "se", "se": "se",
    "europe": "eu", "eu": "eu", "emea": "emea", "apac": "apac", "latam": "latam",
}

# Unambiguous metro/city aliases with known region & country
CITY_ALIASES: dict[str, tuple[str, Optional[str], Optional[str]]] = {
    "sf": ("san francisco", "ca", "us"),
    "san fran": ("san francisco", "ca", "us"),
    "san francisco": ("san francisco", "ca", "us"),
    "nyc": ("new york", "ny", "us"),
    "new york city": ("new york", "ny", "us"),
    "manhattan": ("new york", "ny", "us"),
    "brooklyn": ("new york", "ny", "us"),
    "la": ("los angeles", "ca", "us"),
    "los angeles": ("los angeles", "ca", "us"),
    "dc": ("washington", "dc", "us"),
    "washington dc": ("washington", "dc", "us"),
    "washington d.c": ("washington", "dc", "us"),
    "washington d.c.": ("washington", "dc", "us"),
    "seattle": ("seattle", "wa", "us"),
    "chicago": ("chicago", "il", "us"),
    "boston": ("boston", "ma", "us"),
    "austin": ("austin", "tx", "us"),
    "toronto": ("toronto", "on", "ca_country"),
    "vancouver": ("vancouver", "bc", "ca_country"),
    "montreal": ("montreal", "qc", "ca_country"),
    "berlin": ("berlin", None, "de"),
    "munich": ("munich", None, "de"),
    "tokyo": ("tokyo", None, "jp"),
    "singapore": ("singapore", None, "sg"),
    "dublin": ("dublin", None, "ie"),
    "amsterdam": ("amsterdam", None, "nl"),
    "tel aviv": ("tel aviv", None, "il_country"),
    "bengaluru": ("bangalore", None, "in"),
    "bangalore": ("bangalore", None, "in"),
}

_REMOTE_RE = re.compile(
    r"\b(?:remote|work\s+from\s+home|wfh|telecommute|distributed)\b",
    re.IGNORECASE,
)
_MODALITY_RE = re.compile(
    r"\b(?:hybrid|on[-\s]?site|in[-\s]?office|in[-\s]?person)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedLocation:
    raw: str
    is_remote: bool = False
    city: Optional[str] = None
    region: Optional[str] = None
    country: Optional[str] = None
    # True for tokens like "New York" that match both city ("new york") and state ("ny")
    city_or_region: bool = False

    def canonical_key(self) -> str:
        parts: list[str] = []
        if self.is_remote:
            parts.append("remote")
        if self.city:
            parts.append(f"city:{self.city}")
        if self.region:
            parts.append(f"region:{self.region}")
        if self.country:
            parts.append(f"country:{self.country}")
        if parts:
            return "|".join(parts)
        return f"text:{_norm_loc_token(self.raw)}"


def clean_location_display(location: Optional[str]) -> Optional[str]:
    """Preserve readable display location while trimming and collapsing messy spaces."""
    if location is None:
        return None
    cleaned = _collapse_spaces(str(location))
    cleaned = re.sub(r"\s+,", ",", cleaned)
    return cleaned or None


def _norm_loc_token(value: str) -> str:
    cleaned = _collapse_spaces(value).translate(_APOSTROPHE_TRANS)
    cleaned = _strip_diacritics(cleaned).casefold()
    cleaned = re.sub(r"[()\[\]]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.-/")
    return cleaned


def _parse_region_or_country(token: str, *, prefer_country: bool = False) -> tuple[Optional[str], Optional[str]]:
    """Return (region_code, country_code) for a single location component."""
    t = _norm_loc_token(token)
    if not t:
        return None, None
    t_nodot = t.replace(".", "")

    if t in CA_PROVINCE_NAME_TO_CODE:
        return CA_PROVINCE_NAME_TO_CODE[t], "ca_country"
    if t_nodot in CA_PROVINCE_CODES:
        return t_nodot, "ca_country"

    if prefer_country:
        if t in COUNTRY_ALIASES:
            return None, COUNTRY_ALIASES[t]
        if t_nodot in COUNTRY_ALIASES:
            return None, COUNTRY_ALIASES[t_nodot]

    if t in US_STATE_NAME_TO_CODE:
        return US_STATE_NAME_TO_CODE[t], "us"
    if t_nodot in US_STATE_CODES:
        # 'de' / 'in' / 'il' / 'ca' disambiguation: as a 2nd component after a US city, treated as US state
        if prefer_country and t_nodot in ("de", "in"):
            return None, t_nodot
        return t_nodot, "us"

    if t in COUNTRY_ALIASES:
        return None, COUNTRY_ALIASES[t]
    if t_nodot in COUNTRY_ALIASES:
        return None, COUNTRY_ALIASES[t_nodot]

    return None, None


def _parse_single_location(segment: str) -> Optional[ParsedLocation]:
    raw = clean_location_display(segment)
    if not raw:
        return None

    is_remote = bool(_REMOTE_RE.search(raw))
    # Strip remote & hybrid/onsite markers to inspect remaining geographic scope
    geo = _REMOTE_RE.sub(" ", raw)
    geo = _MODALITY_RE.sub(" ", geo)
    # Turn parentheses and dash separators ("Remote - US", "United States (Remote)") into commas
    geo = re.sub(r"[()\[\]]", ",", geo)
    geo = re.sub(r"\s+[-–—]\s+", ",", geo)
    parts = [p for p in (_norm_loc_token(x) for x in geo.split(",")) if p]

    if not parts:
        return ParsedLocation(raw=raw, is_remote=is_remote)

    # Single geographic token
    if len(parts) == 1:
        tok = parts[0]
        if tok == "new york":
            return ParsedLocation(
                raw=raw, is_remote=is_remote, city="new york", region="ny", country="us", city_or_region=True
            )
        if tok in CITY_ALIASES:
            city, reg, ctry = CITY_ALIASES[tok]
            return ParsedLocation(raw=raw, is_remote=is_remote, city=city, region=reg, country=ctry)
        # Check country or state/province
        reg, ctry = _parse_region_or_country(tok, prefer_country=True)
        if reg or ctry:
            return ParsedLocation(raw=raw, is_remote=is_remote, city=None, region=reg, country=ctry)
        # Try stripping trailing state/country from space-separated strings like "San Francisco CA" or "London UK"
        words = tok.split()
        if len(words) >= 2:
            tail_reg, tail_ctry = _parse_region_or_country(words[-1], prefer_country=(words[-1] in ("uk", "us", "usa", "fr", "de", "au", "jp", "sg", "nl", "ie")))
            if tail_reg or tail_ctry:
                head = " ".join(words[:-1])
                if head in CITY_ALIASES:
                    c, r, co = CITY_ALIASES[head]
                    return ParsedLocation(
                        raw=raw,
                        is_remote=is_remote,
                        city=c,
                        region=tail_reg or r,
                        country=tail_ctry or co,
                    )
                return ParsedLocation(
                    raw=raw, is_remote=is_remote, city=head, region=tail_reg, country=tail_ctry
                )
        return ParsedLocation(raw=raw, is_remote=is_remote, city=tok)

    # Multi-part geographic string: e.g. "San Francisco, CA, USA" or "London, ON, Canada" or "London, UK"
    city: Optional[str] = None
    region: Optional[str] = None
    country: Optional[str] = None

    # Parse from right to left: country (last), region (middle/last), city (first)
    remaining = list(parts)

    # Check last part as country first (explicit countries like USA, UK, Canada, France, Costa Rica)
    last = remaining[-1]
    last_nodot = last.replace(".", "")
    if last in COUNTRY_ALIASES or last_nodot in COUNTRY_ALIASES:
        # Handle "San Francisco, CA" -> "ca" is NOT in COUNTRY_ALIASES ("canada"/"can" is), so "ca" stays region!
        country = COUNTRY_ALIASES.get(last) or COUNTRY_ALIASES.get(last_nodot)
        remaining.pop()

    # Check next rightmost part as state/province (or country if country still None)
    if remaining and len(remaining) >= 2:
        r_code, inferred_country = _parse_region_or_country(remaining[-1], prefer_country=False)
        if r_code:
            region = r_code
            if country is None:
                country = inferred_country
            remaining.pop()
        elif country is None and inferred_country:
            country = inferred_country
            remaining.pop()
    elif len(remaining) == 1 and country is not None:
        # e.g. "Ontario, Canada" or "California, USA" or "London, UK"
        only = remaining[0]
        if only in CITY_ALIASES and only != "new york":
            city, alias_reg, alias_ctry = CITY_ALIASES[only]
            if region is None and (alias_ctry == country or alias_ctry is None):
                region = alias_reg
        else:
            r_code, inferred_country = _parse_region_or_country(only, prefer_country=False)
            if r_code and (inferred_country == country or inferred_country is None):
                if only == "new york":
                    city, region = "new york", "ny"
                else:
                    region = r_code
            else:
                city = only
        remaining = []

    if remaining:
        first = remaining[0]
        if first in CITY_ALIASES:
            alias_city, alias_reg, alias_ctry = CITY_ALIASES[first]
            city = alias_city
            # Only fill region/country from alias if no conflicting explicit region/country was provided
            if region is None and country is None:
                region = alias_reg
                country = alias_ctry
            elif country == alias_ctry and region is None:
                region = alias_reg
        else:
            city = first

    return ParsedLocation(raw=raw, is_remote=is_remote, city=city, region=region, country=country)


def parse_location_variants(location: Optional[str]) -> list[ParsedLocation]:
    """Split compound location strings (';', '|', ' / ') into normalized ParsedLocation entries."""
    if not location:
        return []
    raw_segments = re.split(r"[;|]|\s+/\s+", str(location))
    variants: list[ParsedLocation] = []
    for seg in raw_segments:
        parsed = _parse_single_location(seg)
        if parsed is not None:
            variants.append(parsed)
    return variants


def normalize_location_key(location: Optional[str]) -> str:
    """Return a deterministic canonical key for a location string."""
    variants = parse_location_variants(location)
    if not variants:
        return ""
    keys = sorted(dict.fromkeys(v.canonical_key() for v in variants))
    return " ; ".join(keys)


def _single_location_matches(job: ParsedLocation, pref: ParsedLocation) -> bool:
    """Return True if a single parsed job location satisfies a single parsed user preference."""
    # Case 1: Remote preference (e.g. "Remote" or "Remote - US")
    if pref.is_remote and not pref.city and not pref.region:
        if not job.is_remote:
            return False
        if pref.country:
            return job.country == pref.country
        return True

    # Case 2: Preference specifies a city (possibly with region/country)
    if pref.city:
        # Handle ambiguous "New York" preference matching any NY job OR NYC job
        if pref.city_or_region and pref.region and not job.city:
            return job.region == pref.region and (not job.country or job.country == pref.country)

        if job.city != pref.city:
            # If user asked for "New York" (city_or_region), also allow jobs in NY state
            if pref.city_or_region and pref.region and job.region == pref.region and job.country == pref.country:
                return True
            return False

        # Cities match! Now enforce strict region & country disambiguation so same-name cities
        # in different regions (London, UK vs London, ON, Canada; Portland, OR vs Portland, ME;
        # Paris, France vs Paris, TX; Cambridge, MA vs Cambridge, UK) NEVER cross-match.
        if pref.region:
            if job.region:
                if job.region != pref.region:
                    return False
            elif job.country and pref.country and job.country != pref.country:
                return False
            else:
                # Preference requires a specific state/province, job lacks it
                return False

        if pref.country:
            if job.country:
                if job.country != pref.country:
                    return False
            else:
                # Preference requires a specific country, job lacks it
                return False

        if pref.is_remote and not job.is_remote:
            return False
        return True

    # Case 3: Region/state preference without city (e.g. "California", "Ontario, Canada")
    if pref.region:
        if job.region != pref.region:
            return False
        if pref.country and job.country and job.country != pref.country:
            return False
        if pref.is_remote and not job.is_remote:
            return False
        return True

    # Case 4: Country-only preference (e.g. "United States", "UK", "Canada")
    if pref.country:
        if job.country != pref.country:
            return False
        if pref.is_remote and not job.is_remote:
            return False
        return True

    # Fallback: normalized text containment
    return _norm_loc_token(pref.raw) in _norm_loc_token(job.raw)


def locations_match(job_location: Optional[str], preferences: Sequence[str]) -> bool:
    """Match a job's location against user location preferences using shared normalization.

    An empty preference list accepts all jobs (including missing locations).
    """
    active_prefs = [p for p in preferences if p and str(p).strip()]
    if not active_prefs:
        return True
    job_variants = parse_location_variants(job_location)
    if not job_variants:
        return False

    for pref_str in active_prefs:
        for pref_var in parse_location_variants(pref_str):
            for job_var in job_variants:
                if _single_location_matches(job_var, pref_var):
                    return True
    return False
