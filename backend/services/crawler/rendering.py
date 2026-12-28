"""Render an approved document. Chromium never connects directly to a site."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import os
import threading
from time import monotonic
from typing import Any, Iterator, Optional, Sequence
from urllib.parse import urljoin

from bs4 import BeautifulSoup
import httpx

from services.site_access import SiteAccessError, validate_url


class BrowserRequiredError(RuntimeError):
    """Raised when JavaScript rendering is required but disabled or unavailable in this worker."""


def _configured_browser_concurrency() -> int:
    raw = os.getenv("BROWSER_MAX_CONCURRENCY", "1").strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return 1


_browser_metrics_lock = threading.Lock()
_browser_max_concurrency = _configured_browser_concurrency()
_browser_semaphore = threading.BoundedSemaphore(_browser_max_concurrency)
_browser_active_renders = 0
_browser_max_observed = 0
_browser_total_renders = 0


def reset_browser_metrics(*, max_concurrency: Optional[int] = None) -> None:
    """Reset per-instance browser concurrency counters (intended for tests and cold-start checks)."""
    global _browser_max_concurrency, _browser_semaphore
    global _browser_active_renders, _browser_max_observed, _browser_total_renders
    with _browser_metrics_lock:
        _browser_max_concurrency = max(1, int(max_concurrency)) if max_concurrency is not None else _configured_browser_concurrency()
        _browser_semaphore = threading.BoundedSemaphore(_browser_max_concurrency)
        _browser_active_renders = 0
        _browser_max_observed = 0
        _browser_total_renders = 0


def get_browser_metrics() -> dict[str, int]:
    """Return current and peak Chromium concurrency counts for this worker instance."""
    with _browser_metrics_lock:
        return {
            "max_concurrency": _browser_max_concurrency,
            "active_renders": _browser_active_renders,
            "max_observed_concurrency": _browser_max_observed,
            "total_renders": _browser_total_renders,
        }


@contextmanager
def browser_render_slot() -> Iterator[None]:
    """Enforce bounded per-instance Chromium concurrency (default: 1 browser request per instance)."""
    global _browser_active_renders, _browser_max_observed, _browser_total_renders
    sem = _browser_semaphore
    sem.acquire()
    with _browser_metrics_lock:
        _browser_active_renders += 1
        _browser_total_renders += 1
        if _browser_active_renders > _browser_max_observed:
            _browser_max_observed = _browser_active_renders
    try:
        yield
    finally:
        with _browser_metrics_lock:
            _browser_active_renders = max(0, _browser_active_renders - 1)
        sem.release()


def _load_sync_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise BrowserRequiredError("Playwright/Chromium is not installed in this worker image") from exc
    return sync_playwright

MAX_RENDER_REQUESTS = 80
MAX_POST_BODY_BYTES = 64 * 1024

_CSP_POLICY = (
    "default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval' https: http:; "
    "connect-src https: http:; style-src 'unsafe-inline'; form-action 'none'; "
    "base-uri 'self'; object-src 'none'; worker-src 'none'"
)

_TRACKER_HOST_SUFFIXES = (
    "googletagmanager.com",
    "google-analytics.com",
    "doubleclick.net",
    "facebook.net",
    "segment.com",
    "segment.io",
    "hotjar.com",
    "intercom.io",
    "osano.com",
    "onetrust.com",
    "cookielaw.org",
    "sentry.io",
    "datadoghq.com",
    "newrelic.com",
    "clarity.ms",
    "hubspot.com",
    "hs-scripts.com",
    "ads-twitter.com",
    "amplitude.com",
    "mixpanel.com",
    "fullstory.com",
    "pendo.io",
    "launchdarkly.com",
    "optimizely.com",
    "cloudflareinsights.com",
)


@dataclass
class DiscoveryRenderResult:
    html: str
    captured_json: list[tuple[str, Any]] = field(default_factory=list)
    used_hosts: list[str] = field(default_factory=list)


def _response_headers(resource: httpx.Response, *, origin: Optional[str] = None) -> dict[str, str]:
    headers = {
        k.lower(): v
        for k, v in resource.headers.items()
        if k.lower() in ("content-type", "access-control-allow-origin", "access-control-allow-credentials")
    }
    if origin and "access-control-allow-origin" not in headers:
        headers["access-control-allow-origin"] = origin
    return headers


def _is_json_post(req: Any) -> tuple[bool, bytes, str]:
    if req.method != "POST" or req.resource_type not in {"xhr", "fetch"}:
        return False, b"", ""
    ctype = ""
    for k, v in (req.headers or {}).items():
        if k.lower() == "content-type":
            ctype = str(v)
            break
    raw_body = req.post_data_buffer or b""
    if isinstance(raw_body, str):
        raw_body = raw_body.encode("utf-8", errors="ignore")
    if len(raw_body) > MAX_POST_BODY_BYTES:
        return False, b"", ""
    if "application/json" in ctype.lower():
        return True, raw_body, ctype
    # Accept plain JSON body even when Content-Type was omitted by fetch()
    stripped = raw_body.lstrip()
    if stripped.startswith((b"{", b"[")):
        try:
            json.loads(raw_body.decode("utf-8"))
            return True, raw_body, "application/json"
        except (UnicodeDecodeError, ValueError):
            return False, b"", ""
    return False, b"", ""


def _cache_key(method: str, url: str, body: bytes = b"") -> str:
    if method == "GET":
        return url
    digest = hashlib.sha256(body).hexdigest()[:16]
    return f"POST:{url}:{digest}"


def _is_tracker_host(host: str) -> bool:
    low = host.lower()
    return any(low == suffix or low.endswith("." + suffix) for suffix in _TRACKER_HOST_SUFFIXES)


def _same_registrable_domain(host: str, allowed_hosts: set[str]) -> bool:
    low = host.lower()
    if low in allowed_hosts:
        return True
    parts = [p for p in low.split(".") if p]
    if len(parts) < 2:
        return False
    cand_root = ".".join(parts[-2:])
    for base in allowed_hosts:
        bparts = [p for p in base.split(".") if p]
        if len(bparts) >= 2 and ".".join(bparts[-2:]) == cand_root:
            return True
    return False


def _extract_document_script_hosts(html: str, base_url: str) -> set[str]:
    hosts: set[str] = set()
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all("script", src=True):
        full = urljoin(base_url, str(tag["src"]).strip())
        try:
            validate_url(full)
            h = (httpx.URL(full).host or "").lower()
            if h and not _is_tracker_host(h):
                hosts.add(h)
        except (SiteAccessError, ValueError):
            continue
    for tag in soup.find_all("link", href=True):
        rel = [r.lower() for r in (tag.get("rel") or [])]
        as_attr = (tag.get("as") or "").lower()
        if (
            ("modulepreload" in rel)
            or ("preload" in rel and as_attr == "script")
            or ("preload" in rel and as_attr == "fetch" and httpx.URL(str(tag["href"]).strip()).path.endswith(".json"))
        ):
            full = urljoin(base_url, str(tag["href"]).strip())
            try:
                validate_url(full)
                h = (httpx.URL(full).host or "").lower()
                if h and not _is_tracker_host(h):
                    hosts.add(h)
            except (SiteAccessError, ValueError):
                continue
    return hosts


def render(
    response: httpx.Response,
    rule: Any,
    client: httpx.Client,
    *,
    prefetched_responses: Optional[dict[str, httpx.Response]] = None,
) -> str:
    base = str(response.url.copy_with(path=response.url.path or "/", fragment=None))
    origin = str(response.url.copy_with(path="/", query=None, fragment=None)).rstrip("/")
    deadline = monotonic() + 45
    remaining = 24 * 1024 * 1024
    requests = 0
    errors: list[Exception] = []

    def intercept(route):
        nonlocal remaining, requests
        req = route.request
        if req.resource_type == "document" and req.url == base and not requests:
            requests += 1
            return route.fulfill(
                body=response.content,
                content_type="text/html; charset=utf-8",
                headers={"Content-Security-Policy": _CSP_POLICY},
            )

        if req.method == "OPTIONS" and req.resource_type in {"xhr", "fetch"}:
            try:
                rule.scoped(req.url)
            except (ValueError, SiteAccessError):
                return route.abort()
            return route.fulfill(
                status=204,
                headers={
                    "access-control-allow-origin": origin,
                    "access-control-allow-methods": "GET, POST, OPTIONS",
                    "access-control-allow-headers": req.headers.get("access-control-request-headers", "content-type"),
                },
                body=b"",
            )

        manifest = req.resource_type == "other" and httpx.URL(req.url).path.endswith(".json")
        is_get = req.method == "GET" and (manifest or req.resource_type in {"script", "xhr", "fetch"})
        is_post, post_body, post_ctype = _is_json_post(req)
        if (
            (not is_get and not is_post)
            or requests >= MAX_RENDER_REQUESTS + 1
            or monotonic() >= deadline
            or remaining <= 0
        ):
            return route.abort()
        try:
            rule.scoped(req.url)
        except (ValueError, SiteAccessError):
            return route.abort()
        requests += 1
        key = _cache_key(req.method, req.url, post_body)
        try:
            cached = prefetched_responses.get(key) if prefetched_responses is not None else None
            if cached is not None:
                rule.scoped(str(cached.url))
                resource = cached
            elif is_post:
                resource = client.post(
                    req.url,
                    content=post_body,
                    timeout=8,
                    headers={"Origin": origin, "Content-Type": post_ctype, "Accept": "application/json"},
                )
                if prefetched_responses is not None:
                    prefetched_responses[key] = resource
            else:
                # SiteClient applies the same DNS pinning and host check at every redirect.
                resource = client.get(req.url, timeout=8, headers={"Origin": origin})
                if prefetched_responses is not None:
                    prefetched_responses[req.url] = resource
                    prefetched_responses[str(resource.url)] = resource
            remaining -= len(resource.content)
            if remaining < 0:
                raise SiteAccessError("Browser transfer budget exceeded")
        except (SiteAccessError, ValueError, httpx.HTTPError) as exc:
            errors.append(exc)
            return route.abort()
        return route.fulfill(
            status=resource.status_code,
            headers=_response_headers(resource, origin=origin),
            body=resource.content,
        )

    sync_playwright = _load_sync_playwright()
    with browser_render_slot():
        with sync_playwright() as driver:
            browser = driver.chromium.launch(
                proxy={"server": "http://127.0.0.1:1", "bypass": "<-loopback>"}
            )
            try:
                context = browser.new_context(service_workers="block", accept_downloads=False)
                context.route("**/*", intercept)
                page = context.new_page()
                page.goto(base, wait_until="domcontentloaded", timeout=45000)
                timeout = max(1, int((deadline - monotonic()) * 1000))
                if rule.type == "empty_only":
                    page.get_by_text(rule.empty_text, exact=False).first.wait_for(timeout=timeout)
                else:
                    selector = rule.selector or 'script[type="application/ld+json"]'
                    ready = page.locator(selector)
                    if rule.empty_text:
                        ready = ready.or_(page.get_by_text(rule.empty_text, exact=False))
                    ready.first.wait_for(state="attached", timeout=timeout)
                if errors:
                    raise errors[0]
                return page.content()
            finally:
                browser.close()


def render_for_discovery(
    response: httpx.Response,
    allowed_hosts: Sequence[str],
    client: httpx.Client,
    *,
    prefetched_responses: Optional[dict[str, httpx.Response]] = None,
    timeout_seconds: float = 20.0,
) -> DiscoveryRenderResult:
    """Render an approved page during discovery without letting Chromium access the network directly.

    Allows same-registrable-domain API/script hosts and non-tracker script CDN hosts explicitly
    declared by the approved HTML document. Every fetch still passes through ``SiteClient`` and
    is cached into ``prefetched_responses`` so dry-run verification does not refetch subresources.
    """
    allowed = {host.strip().lower() for host in allowed_hosts if isinstance(host, str) and host.strip()}
    base = str(response.url.copy_with(path=response.url.path or "/", fragment=None))
    origin = str(response.url.copy_with(path="/", query=None, fragment=None)).rstrip("/")
    doc_script_hosts = _extract_document_script_hosts(response.text, base)
    deadline = monotonic() + max(2.0, float(timeout_seconds))
    remaining = 24 * 1024 * 1024
    requests = 0
    captured_json: list[tuple[str, Any]] = []
    used_hosts: list[str] = []
    seen_hosts: set[str] = set()

    def _record_host(host: str) -> None:
        low = host.lower()
        if low and low not in seen_hosts:
            seen_hosts.add(low)
            used_hosts.append(low)

    def check_scope(url: str, *, resource_type: str) -> str:
        validate_url(url)
        host = (httpx.URL(url).host or "").lower()
        if _same_registrable_domain(host, allowed):
            return host
        if _is_tracker_host(host):
            raise ValueError("Tracker host blocked")
        if resource_type in {"script", "other"} and host in doc_script_hosts:
            return host
        raise ValueError("URL outside discovery render scope")

    def intercept(route):
        nonlocal remaining, requests
        req = route.request
        if req.resource_type == "document" and req.url == base and not requests:
            requests += 1
            return route.fulfill(
                body=response.content,
                content_type="text/html; charset=utf-8",
                headers={"Content-Security-Policy": _CSP_POLICY},
            )

        if req.method == "OPTIONS" and req.resource_type in {"xhr", "fetch"}:
            try:
                check_scope(req.url, resource_type=req.resource_type)
            except (ValueError, SiteAccessError):
                return route.abort()
            return route.fulfill(
                status=204,
                headers={
                    "access-control-allow-origin": origin,
                    "access-control-allow-methods": "GET, POST, OPTIONS",
                    "access-control-allow-headers": req.headers.get("access-control-request-headers", "content-type"),
                },
                body=b"",
            )

        manifest = req.resource_type == "other" and httpx.URL(req.url).path.endswith(".json")
        is_get = req.method == "GET" and (manifest or req.resource_type in {"script", "xhr", "fetch"})
        is_post, post_body, post_ctype = _is_json_post(req)
        if (
            (not is_get and not is_post)
            or requests >= MAX_RENDER_REQUESTS + 1
            or monotonic() >= deadline
            or remaining <= 0
        ):
            return route.abort()
        try:
            req_host = check_scope(req.url, resource_type=req.resource_type)
        except (ValueError, SiteAccessError):
            return route.abort()
        requests += 1
        key = _cache_key(req.method, req.url, post_body)
        try:
            cached = prefetched_responses.get(key) if prefetched_responses is not None else None
            if cached is not None:
                res_host = check_scope(str(cached.url), resource_type=req.resource_type)
                resource = cached
            elif is_post:
                resource = client.post(
                    req.url,
                    content=post_body,
                    timeout=8,
                    headers={"Origin": origin, "Content-Type": post_ctype, "Accept": "application/json"},
                )
                res_host = check_scope(str(resource.url), resource_type=req.resource_type)
                if prefetched_responses is not None:
                    prefetched_responses[key] = resource
            else:
                resource = client.get(req.url, timeout=8, headers={"Origin": origin})
                res_host = check_scope(str(resource.url), resource_type=req.resource_type)
                if prefetched_responses is not None:
                    prefetched_responses[req.url] = resource
                    prefetched_responses[str(resource.url)] = resource
            _record_host(req_host)
            _record_host(res_host)
            remaining -= len(resource.content)
            if remaining < 0:
                raise SiteAccessError("Browser transfer budget exceeded")
            ctype = (resource.headers.get("content-type") or "").lower()
            if is_get and (req.resource_type in {"xhr", "fetch"} or "application/json" in ctype or manifest):
                try:
                    parsed = json.loads(resource.text)
                except (ValueError, TypeError):
                    parsed = None
                if isinstance(parsed, (dict, list)):
                    captured_json.append((str(resource.url), parsed))
        except (SiteAccessError, ValueError, httpx.HTTPError):
            return route.abort()
        return route.fulfill(
            status=resource.status_code,
            headers=_response_headers(resource, origin=origin),
            body=resource.content,
        )

    sync_playwright = _load_sync_playwright()
    with browser_render_slot():
        with sync_playwright() as driver:
            browser = driver.chromium.launch(
                proxy={"server": "http://127.0.0.1:1", "bypass": "<-loopback>"}
            )
            try:
                context = browser.new_context(service_workers="block", accept_downloads=False)
                context.route("**/*", intercept)
                page = context.new_page()
                nav_timeout = max(1000, int((deadline - monotonic()) * 1000))
                try:
                    page.goto(base, wait_until="networkidle", timeout=nav_timeout)
                except Exception:
                    try:
                        page.wait_for_timeout(400)
                    except Exception:
                        pass
                return DiscoveryRenderResult(
                    html=page.content(),
                    captured_json=captured_json,
                    used_hosts=used_hosts,
                )
            finally:
                browser.close()
