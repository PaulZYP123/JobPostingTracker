"""Execute one page of a declarative, versioned career-site rule."""
from __future__ import annotations

from contextlib import contextmanager
from email.utils import parsedate_to_datetime
import json
import re
from typing import Literal
from urllib.parse import quote, urljoin

import httpx
import soupsieve
from bs4 import BeautifulSoup
from defusedxml import ElementTree
from pydantic import BaseModel, ConfigDict, Field, model_validator

from databases.jobs.repository import to_unix_timestamp
from services.site_access import validate_url
from . import workday
from .extractors import (CareerSiteFetcher, DeterministicExtractor, detect_ats_from_url,
                         discover_ats_in_html, extract_json_ld_job_postings)
from .models import ExtractedJob
from .rendering import render
from .utils import normalize_url, normalize_url_key


@contextmanager
def _scoped_client(client, rule):
    hook = lambda request: rule.scoped(str(request.url))
    hooks = client.event_hooks["request"]
    hooks.append(hook)
    try:
        yield
    finally:
        try:
            hooks.remove(hook)
        except ValueError:
            pass


class PaginationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    mode: Literal["page", "offset", "cursor", "next_link", "discover"]
    param: str | None = Field(default=None, min_length=1, max_length=64)
    start: int = Field(default=1, ge=0)
    step: int = Field(default=1, ge=1, le=1000)
    location: Literal["query", "body"] = "query"
    cursor_path: str | None = None

    @model_validator(mode="after")
    def check_pagination(self):
        if self.mode in ("page", "offset", "cursor") and not self.param:
            raise ValueError("Pagination mode requires param")
        if self.cursor_path and not all(self.cursor_path.split(".")):
            raise ValueError("Invalid cursor_path")
        return self


class Blueprint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    type: Literal["ats_api", "json_ld", "feed", "embedded_json", "html_list", "json_api", "empty_only"]
    allowed_hosts: list[str] = Field(min_length=1, max_length=32)
    max_pages: int = Field(ge=1, le=100)
    endpoint: str | None = None
    selector: str | None = None
    fields: dict[Literal["title", "url", "id", "location", "locations", "qualifications", "employment_type"], str] = Field(default_factory=dict)
    assignment: str | None = Field(default=None, pattern=r"^[a-zA-Z_$][\w$]*(\.[a-zA-Z_$][\w$]*)*$")
    url_prefix: str | None = Field(default=None, min_length=1)
    items: str = ""
    total: str | None = None
    next: str | None = None
    empty_text: str | None = None
    render: bool = False
    pagination: PaginationConfig | None = None

    @model_validator(mode="after")
    def check_rule(self):
        common = {"type", "allowed_hosts", "max_pages", "endpoint"}
        supported = {
            "ats_api": {"next", "pagination"},
            "json_api": {"fields", "items", "total", "next", "pagination"},
            "embedded_json": {"assignment", "url_prefix", "fields", "items", "selector", "render", "total", "next", "pagination"},
            "html_list": {"fields", "selector", "render", "total", "next", "empty_text", "pagination"},
            "json_ld": {"fields", "render", "total", "next", "pagination"},
            "feed": {"fields"},
            "empty_only": {"selector", "empty_text", "render"},
        }
        if self.model_fields_set - common - supported[self.type]:
            raise ValueError("Unexpected setting for source type")
        if self.type != "html_list":
            paths = [*self.fields.values(), self.items]
            if self.type in ("ats_api", "embedded_json", "json_api"):
                paths.extend([self.total, self.next])
            if any(key and not all(key.split(".")) for key in paths):
                raise ValueError("Invalid field path")
        for host in self.allowed_hosts:
            validate_url("https://" + host)
            if httpx.URL("https://" + host).host != host:
                raise ValueError("Expected an exact lowercase hostname")
        if self.type in ("embedded_json", "html_list", "empty_only") and not self.selector:
            raise ValueError("Missing selector")
        if self.type == "empty_only" and not self.empty_text:
            raise ValueError("Missing empty-state evidence")
        if self.type in ("json_api", "embedded_json", "html_list") or self.fields:
            required = {"title", "id"} if self.url_prefix else {"title", "url"}
            if self.url_prefix and ("url" in self.fields or not self.url_prefix.endswith("/")):
                raise ValueError("Use a directory prefix and an ID instead of a URL mapping")
            if not required <= self.fields.keys() or not all(self.fields.values()):
                raise ValueError("Missing field mapping")
        if self.selector:
            soupsieve.compile(self.selector)
        if self.type == "html_list":
            for expr in self.fields.values():
                selector, sep, attr = expr.partition("@")
                if sep and not attr:
                    raise ValueError("Missing attribute")
                if selector:
                    soupsieve.compile(selector)
        if self.type in ("html_list", "empty_only", "json_ld"):
            for selector in (self.total, self.next):
                if selector:
                    soupsieve.compile(selector)
        return self

    def scoped(self, url):
        validate_url(url)
        if httpx.URL(url).host not in self.allowed_hosts:
            raise ValueError("URL outside blueprint scope")
        return url


def path(data, key, *, optional=False):
    if key:
        for part in key.split("."):
            if optional:
                if isinstance(data, list) and part.isdecimal():
                    idx = int(part)
                    if idx >= len(data):
                        return None
                    data = data[idx]
                elif isinstance(data, dict) and part in data:
                    data = data[part]
                else:
                    return None
            else:
                data = data[int(part)] if isinstance(data, list) and part.isdecimal() else data[part]
    return data


def embedded_data(soup, rule):
    for script in soup.select(rule.selector):
        text = (script.string or "").strip()
        if not rule.assignment:
            return json.loads(text)
        match = re.match(re.escape(rule.assignment) + r"\s*=\s*", text)
        if match:
            value, end = json.JSONDecoder().raw_decode(text, match.end())
            if text[end:].strip() and not text[end:].lstrip().startswith(";"):
                raise ValueError("Expected a literal JSON assignment")
            return value
    raise ValueError("Missing embedded data")


def html_value(card, expr, *, optional=False):
    selector, _, attr = expr.partition("@")
    node = card.select_one(selector) if selector else card
    if node is None:
        if optional:
            return None
        raise ValueError(f"Missing mapped element {selector}")
    if attr:
        return node.get(attr) if optional else node[attr]
    return node.get_text(" ", strip=True)


def feed_rows(content):
    root = ElementTree.fromstring(content)
    if root.tag.split("}")[-1] not in ("rss", "feed", "RDF"):
        raise ValueError("Not an RSS or Atom document")
    for item in root.iter():
        if item.tag.split("}")[-1] in ("item", "entry"):
            row = {}
            for child in item:
                tag = child.tag.split("}")[-1]
                val = child.get("href") or child.text
                if tag == "link" and tag in row:
                    if child.get("rel") == "alternate" and val:
                        row[tag] = val
                    continue
                row[tag] = val
            yield row


def _publication_time(raw):
    if not raw:
        return None
    try:
        stamp = to_unix_timestamp(raw)
        if stamp is not None:
            return stamp
        return to_unix_timestamp(parsedate_to_datetime(raw))
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _board_dates(page, jobs):
    """Reuse the approved board HTML. Only accept unambiguous card-to-job matches."""
    keys = {normalize_url_key(job.canonical_url) for job in jobs}
    dates = {}
    soup = BeautifulSoup(page.text, "html.parser")
    for card in soup.select("li, article, [itemtype$='/JobPosting']"):
        times = card.select(".listing-posted time[datetime], [itemprop='datePosted']")
        if not times:
            continue
        matches = set()
        for link in card.select("a[href]"):
            try:
                key = normalize_url_key(link["href"], base_url=str(page.url))
            except ValueError:
                continue
            if key in keys:
                matches.add(key)
        if len(matches) == 1:
            key = matches.pop()
            for tag in times:
                stamp = _publication_time(tag.get("datetime") or tag.get("content"))
                if stamp is not None:
                    dates.setdefault(key, set()).add(stamp)
    return {key: next(iter(values)) for key, values in dates.items() if len(values) == 1}


def mapped_job(row, fields, base, prefix=None):
    required = {"title", "id"} if prefix else {"title", "url"}
    values = {name: path(row, key, optional=(name not in required)) for name, key in fields.items()}
    if prefix:
        key = values["id"]
        if not isinstance(key, (int, str)) or str(key).strip() in ("", ".", ".."):
            raise ValueError("Missing or invalid posting ID")
        values["url"] = prefix + quote(str(key), safe="")
    raw = values.pop("url")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Missing job URL")
    identifier = values.pop("id", None)
    return ExtractedJob(canonical_url=normalize_url(raw, base_url=base),
                        source_job_id=str(identifier) if identifier is not None else None, **values)


def _ats_endpoint(board, rule, explicit_endpoint):
    provider, slug, extra = board
    if provider not in ("greenhouse", "lever", "ashby", "smartrecruiters", "workday"):
        raise ValueError("Unsupported ATS board")
    if not slug or not all(c.isalnum() or c in "_-." for c in slug) or slug in (".", ".."):
        raise ValueError("Invalid ATS identifier")
    host = "api.eu.lever.co" if extra.get("region") == "eu" else "api.lever.co"
    if provider == "workday":
        api = f"https://{extra['host']}/wday/cxs/{extra['tenant']}/{slug}/jobs"
    else:
        api = {
            "greenhouse": f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
            "lever": f"https://{host}/v0/postings/{slug}?mode=json",
            "ashby": f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
            "smartrecruiters": f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100",
        }[provider]
    if rule.endpoint and explicit_endpoint != api:
        raise ValueError("ATS endpoint does not match board")
    return rule.scoped(api)


def _parse_non_ats_response(rule, response, site_url, client, *, prefetched_responses=None, board_page=None):
    base = str(response.url)
    evidence = {"url": base, "site_url": site_url, "type": rule.type,
                "rendered": rule.render, "max_pages": rule.max_pages}
    total, controls, jobs = None, {}, []
    extractor = DeterministicExtractor()
    fetcher = CareerSiteFetcher()
    if rule.type == "feed":
        for row in feed_rows(response.content):
            fields = rule.fields or {"title": "title", "url": "link"}
            if not rule.fields and ("guid" in row or "id" in row):
                fields["id"] = "guid" if "guid" in row else "id"
            job = mapped_job(row, fields, base)
            job.posted_at = _publication_time(row.get("pubDate") or row.get("published") or row.get("date"))
            jobs.append(job)
        if board_page is not None and board_page is not response and any(j.posted_at is None for j in jobs):
            dates = _board_dates(board_page, jobs)
            for job in jobs:
                if job.posted_at is None:
                    job.posted_at = dates.get(normalize_url_key(job.canonical_url))
    else:
        if rule.type != "json_api":
            html = (
                render(response, rule, client, prefetched_responses=prefetched_responses)
                if rule.render
                else response.text
            )
            soup = BeautifulSoup(html, "html.parser")
        if rule.type in ("json_api", "embedded_json"):
            if rule.type == "embedded_json":
                data = embedded_data(soup, rule)
            else:
                data = response.json()
            rows = path(data, rule.items)
            if not isinstance(rows, list):
                raise ValueError("Expected listing array")
            jobs = [mapped_job(row, rule.fields, base, rule.url_prefix) for row in rows]
            if rule.total:
                total = path(data, rule.total, optional=True)
            next_key = (rule.pagination.cursor_path if rule.pagination and rule.pagination.cursor_path else rule.next)
            if next_key:
                nxt = path(data, next_key, optional=True)
                if nxt not in (None, ""):
                    controls["next"] = nxt
        elif rule.type == "empty_only":
            if soup.select_one(rule.selector):
                raise ValueError("Listing cards contradict empty state")
            for node in soup.select("script,style,template,noscript,[hidden]"):
                node.decompose()
            if rule.empty_text not in soup.get_text(" ", strip=True):
                raise ValueError("Empty state absent or contradicted by cards")
            evidence["empty_text"] = rule.empty_text
        else:
            if rule.total:
                raw_total = html_value(soup, rule.total, optional=True)
                if raw_total is not None:
                    match = re.search(r"\d[\d,]*", str(raw_total))
                    if not match:
                        raise ValueError("Invalid reported total")
                    total = int(match.group(0).replace(",", ""))
            link = soup.select_one(rule.next or 'a[rel="next"]')
            href = link.get("href") if link else None
            if isinstance(href, str) and href.strip():
                controls["next"] = rule.scoped(urljoin(base, href))
            if rule.type == "html_list":
                cards = soup.select(rule.selector)
                if not cards and rule.empty_text:
                    for node in soup.select("script,style,template,noscript,[hidden]"):
                        node.decompose()
                    if rule.empty_text not in soup.get_text(" ", strip=True):
                        raise ValueError("Neither listings nor expected empty text found")
                    evidence["empty_text"] = rule.empty_text
                required = {"title", "id"} if rule.url_prefix else {"title", "url"}
                for card in cards:
                    values = {
                        key: html_value(card, expr, optional=(key not in required))
                        for key, expr in rule.fields.items()
                    }
                    jobs.append(mapped_job(values, {key: key for key in values}, base))
            else:
                rows = extract_json_ld_job_postings(soup)
                if rule.fields:
                    jobs = [mapped_job(row, rule.fields, base) for row in rows]
                else:
                    for row in rows:
                        url = row.get("url")
                        if url is None or (isinstance(url, str) and not url.strip()):
                            if len(rows) != 1:
                                raise ValueError("Multiple postings require explicit URLs")
                            url = base
                            evidence["url_source"] = "single_posting_page"
                        row["url"] = normalize_url(url, base_url=base)
                    candidates = fetcher._build_json_ld_result(rows, base)
                    jobs = [extractor.extract(c)[0] for c in candidates.candidates]
    if rule.type == "json_ld" and len({job.canonical_url for job in jobs}) != len(jobs):
        raise ValueError("Multiple postings require distinct URLs")
    for job in jobs:
        rule.scoped(job.canonical_url)
    if total is not None and (type(total) is not int or total < 0):
        raise ValueError("Invalid reported total")
    return dict(staged_jobs=[job.model_dump(mode="json") for job in jobs],
                source_evidence=evidence, reported_total=total, paging_controls=controls)


def _parse_ats_page(rule, provider, slug, extra, endpoint, site_url, client, *,
                    offset=0, page_response=None, prefetched_responses=None):
    evidence = {"url": endpoint, "site_url": site_url, "type": rule.type,
                "rendered": rule.render, "max_pages": rule.max_pages,
                "board": slug, "provider": provider, "board_extra": extra}
    total, controls, jobs = None, {}, []
    extractor = DeterministicExtractor()
    fetcher = CareerSiteFetcher()
    if provider == "workday":
        reported, items = workday.fetch_page(client, endpoint, offset)
        board_url = workday.board_url(extra["host"], extra["tenant"], slug)
        total = reported if offset == 0 else None
        if items and (offset == 0 and reported > len(items) or offset > 0):
            controls["next"] = {"offset": offset + len(items)}
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("Unmapped ATS listing")
            jobs.append(extractor._extract_workday(item, workday.posting_url(board_url, item)))
    else:
        if page_response is not None:
            response = page_response
        elif prefetched_responses is not None and endpoint in prefetched_responses:
            response = prefetched_responses[endpoint]
            rule.scoped(str(response.url))
        else:
            response = client.get(endpoint)
            if prefetched_responses is not None:
                prefetched_responses[endpoint] = response
                prefetched_responses[str(response.url)] = response
        if response.url.path != httpx.URL(endpoint).path or response.url.host != httpx.URL(endpoint).host:
            raise ValueError("ATS response outside selected board")
        evidence["url"] = str(response.url)
        data = response.json()
        rows = data if provider == "lever" else data["content" if provider == "smartrecruiters" else "jobs"]
        if isinstance(data, dict):
            total = data.get("totalFound", data.get("meta", {}).get("total"))
            next_key = (rule.pagination.cursor_path if rule.pagination and rule.pagination.cursor_path else rule.next)
            if next_key:
                nxt = path(data, next_key, optional=True)
                if nxt not in (None, ""):
                    controls["next"] = nxt
        candidates = fetcher._build_ats_candidates(provider, rows)
        if not candidates.is_complete:
            raise ValueError("Unmapped ATS listing")
        jobs = [extractor.extract(c)[0] for c in candidates.candidates]
    for job in jobs:
        rule.scoped(job.canonical_url)
    if total is not None and (type(total) is not int or total < 0):
        raise ValueError("Invalid reported total")
    return dict(staged_jobs=[job.model_dump(mode="json") for job in jobs],
                source_evidence=evidence, reported_total=total, paging_controls=controls)


def fetch_page_request(rule, req_spec, client, *, site_url, prefetched_responses=None):
    """Fetch and parse a single paginated page (GET or POST JSON) under the blueprint's scope."""
    method = req_spec.get("method", "GET").upper()
    url = rule.scoped(req_spec["url"])
    with _scoped_client(client, rule):
        if rule.type == "ats_api" and req_spec.get("provider"):
            return _parse_ats_page(
                rule,
                req_spec["provider"],
                req_spec["board"],
                req_spec.get("board_extra") or {},
                url,
                site_url,
                client,
                offset=int(req_spec.get("offset") or 0),
                prefetched_responses=prefetched_responses,
            )
        if method == "POST":
            response = client.post(url, json=req_spec.get("body") or {}, headers={"Accept": "application/json"})
        elif prefetched_responses is not None and url in prefetched_responses:
            response = prefetched_responses[url]
            rule.scoped(str(response.url))
        else:
            response = client.get(url)
            if prefetched_responses is not None:
                prefetched_responses[url] = response
                prefetched_responses[str(response.url)] = response
        return _parse_non_ats_response(rule, response, site_url, client, prefetched_responses=prefetched_responses)


def validate_source_scope(rule, website):
    """Check the configured endpoints before any network access."""
    rule.scoped(website)
    explicit_endpoint = rule.scoped(urljoin(website, rule.endpoint)) if rule.endpoint else website
    endpoint = explicit_endpoint
    if rule.url_prefix:
        rule.scoped(urljoin(endpoint, rule.url_prefix))
    initial_board = None
    if rule.type == "ats_api":
        initial_board = detect_ats_from_url(website)
        if initial_board:
            endpoint = _ats_endpoint(initial_board, rule, explicit_endpoint)

    return explicit_endpoint, endpoint, initial_board


def execute(rule, website, client, *, initial_response=None, prefetched_responses=None):
    """Fetch once per required resource. Return evidence without reconciling inventory."""
    explicit_endpoint, endpoint, initial_board = validate_source_scope(rule, website)
    with _scoped_client(client, rule):
        if initial_response is not None:
            rule.scoped(str(initial_response.url))
            page = initial_response
        else:
            page = client.get(website)
        if prefetched_responses is not None:
            prefetched_responses[website] = page
            prefetched_responses[str(page.url)] = page

        board = None
        if rule.type == "ats_api":
            final_board = detect_ats_from_url(str(page.url))
            if initial_board and final_board != initial_board:
                raise ValueError("Board changed during redirect")
            if not final_board and not initial_board:
                soup = BeautifulSoup(page.text, "html.parser")
                final_board = discover_ats_in_html(soup, page.text, str(page.url))
            if not final_board:
                raise ValueError("Unsupported ATS board")
            board = final_board
            endpoint = _ats_endpoint(board, rule, explicit_endpoint)

        if board:
            provider, slug, extra = board
            reuse = page if (provider != "workday" and endpoint in (website, str(page.url))) else None
            return _parse_ats_page(
                rule, provider, slug, extra, endpoint, str(page.url), client,
                page_response=reuse, prefetched_responses=prefetched_responses,
            )

        if endpoint in (website, str(page.url)):
            response = page
        elif prefetched_responses is not None and endpoint in prefetched_responses:
            response = prefetched_responses[endpoint]
            rule.scoped(str(response.url))
        else:
            response = client.get(endpoint)
            if prefetched_responses is not None:
                prefetched_responses[endpoint] = response
                prefetched_responses[str(response.url)] = response
        return _parse_non_ats_response(rule, response, str(page.url), client,
                                       prefetched_responses=prefetched_responses, board_page=page)
