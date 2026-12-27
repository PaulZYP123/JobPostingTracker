"""Render an approved document. Chromium never connects directly to a site."""
from time import monotonic

import httpx
from playwright.sync_api import sync_playwright

from services.site_access import SiteAccessError


def render(response, rule, client):
    base = str(response.url.copy_with(path=response.url.path or "/", fragment=None))
    deadline = monotonic() + 45
    remaining = 24 * 1024 * 1024
    requests = 0
    errors = []
    # Keep browser networking disabled even for connections outside Playwright routing.
    policy = ("default-src 'none'; script-src 'unsafe-inline' https: http:; "
              "connect-src https: http:; style-src 'unsafe-inline'; form-action 'none'; "
              "base-uri 'self'; object-src 'none'; worker-src 'none'")

    def intercept(route):
        nonlocal remaining, requests
        req = route.request
        if req.resource_type == "document" and req.url == base and not requests:
            requests += 1
            return route.fulfill(body=response.content, content_type="text/html; charset=utf-8",
                                 headers={"Content-Security-Policy": policy})
        manifest = req.resource_type == "other" and httpx.URL(req.url).path.endswith(".json")
        if (req.method != "GET" or (not manifest and req.resource_type not in {"script", "xhr", "fetch"})
                or requests >= 41 or monotonic() >= deadline or remaining <= 0):
            return route.abort()
        try:
            rule.scoped(req.url)
        except (ValueError, SiteAccessError):
            return route.abort()
        requests += 1
        try:
            # SiteClient applies the same DNS pinning and host check at every redirect.
            origin = str(response.url.copy_with(path="/", query=None, fragment=None)).rstrip("/")
            resource = client.get(req.url, timeout=5, headers={"Origin": origin})
            remaining -= len(resource.content)
            if remaining < 0:
                raise SiteAccessError("Browser transfer budget exceeded")
        except (SiteAccessError, ValueError, httpx.HTTPError) as exc:
            errors.append(exc)
            return route.abort()
        headers = {k: v for k, v in resource.headers.items()
                   if k in ("content-type", "access-control-allow-origin")}
        return route.fulfill(status=resource.status_code, headers=headers, body=resource.content)

    with sync_playwright() as driver:
        browser = driver.chromium.launch(proxy={"server": "http://127.0.0.1:1",
                                                 "bypass": "<-loopback>"})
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
