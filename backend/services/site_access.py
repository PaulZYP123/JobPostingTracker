"""Bounded, public-only HTTP access shared by career-site discovery and crawling."""
from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from ipaddress import ip_address
import re
from socket import getaddrinfo, SOCK_STREAM
from time import sleep
from urllib.parse import urljoin, urlsplit

import httpx


class SiteAccessError(RuntimeError):
    """A site failed validation. Do not treat this as an empty board."""


class UnsafeDestination(SiteAccessError):
    """A prohibited destination must never be retried."""


def validate_url(value: str) -> None:
    try:
        if "\\" in value or any(c.isspace() or not c.isprintable() for c in value):
            raise ValueError
        parts = urlsplit(value)
        url = httpx.URL(value)
        host = url.raw_host.decode("ascii")
        if (url.scheme not in ("http", "https") or not parts.netloc or "@" in parts.netloc
                or parts.port == 0 or len(host) > 253 or len(value) > 2048
                or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
                or host.endswith((".local", ".localhost", ".internal"))):
            raise ValueError
    except (ValueError, httpx.InvalidURL) as exc:
        raise UnsafeDestination("Expected a public HTTP(S) website without credentials") from exc


class PublicTransport(httpx.HTTPTransport):
    """Connect to a checked IP while keeping the original Host and TLS server name."""

    def __init__(self):
        # Never reuse an IP-keyed TLS connection for a different hostname.
        super().__init__(trust_env=False, limits=httpx.Limits(max_keepalive_connections=0))

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.raw_host.decode("ascii")
        port = request.url.port or (443 if request.url.scheme == "https" else 80)
        try:
            addresses = getaddrinfo(host, port, type=SOCK_STREAM)
        except OSError as exc:
            raise httpx.ConnectError("DNS resolution failed", request=request) from exc
        if not addresses:
            raise httpx.ConnectError("DNS returned no addresses", request=request)
        for entry in addresses:
            ip = ip_address(entry[4][0])
            if not ip.is_global or ip.is_multicast or ip.is_reserved:
                raise UnsafeDestination("Non-public DNS destination")
        pinned = httpx.Request(
            request.method, request.url.copy_with(host=addresses[0][4][0]),
            headers=request.headers, stream=request.stream,
            extensions={**request.extensions, "sni_hostname": host},
        )
        return super().handle_request(pinned)


def retry_delay(header: str | None) -> float:
    if header:
        try:
            if header.isdigit():
                return max(3, float(header))
            when = parsedate_to_datetime(header)
            return max(3, (when - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            pass
    return 3


def _challenge(response: httpx.Response) -> bool:
    if response.headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    if "json" in response.headers.get("content-type", "").lower():
        return False
    sample = response.text[:150000].lower()
    return any(marker in sample for marker in (
        "verify you are human", "verify you are a human", "are you a robot",
        "complete the captcha", "captcha required", "<title>captcha",
        "challenge-platform/", "checking your browser", "id=\"captcha-form\"",
    )) or bool(re.search(r"(?:^|>)\s*captcha\s*(?:<|$)", sample))


def _check_redirect(response: httpx.Response) -> None:
    # Check raw Location before HTTPX normalizes it or builds a new request.
    if not response.has_redirect_location:
        return
    location = response.headers["location"]
    if not location or any(c.isspace() or not c.isprintable() for c in location):
        raise UnsafeDestination("Invalid redirect location")
    try:
        validate_url(urljoin(str(response.url), location))
    except ValueError as exc:
        raise UnsafeDestination("Invalid redirect location") from exc


class SiteClient(httpx.Client):
    """One retry budget per URL, including Workday's read-only search POST."""

    def __init__(self, *, headers=None, timeout=20.0, transport=None):
        if transport is not None and not isinstance(transport, httpx.MockTransport):
            raise TypeError("Only an offline transport can override public DNS validation")
        super().__init__(headers=headers, timeout=timeout, trust_env=False,
                         event_hooks={"response": [_check_redirect]},
                         transport=transport if transport is not None else PublicTransport())

    def request(self, method, url, **kwargs):
        validate_url(str(url))
        # The only callers are buffered GETs and JSON search POSTs.
        kwargs.pop("auth", None)
        kwargs.pop("follow_redirects", None)
        request = self.build_request(method, url, **kwargs)
        for _ in range(6):
            validate_url(str(request.url))
            response = self._fetch(request)
            if not response.has_redirect_location:
                return response
            request = response.next_request
        raise SiteAccessError("Too many redirects")

    def _fetch(self, request: httpx.Request) -> httpx.Response:
        for attempt in range(1, 4):
            delay = 3
            try:
                response = self.send(request, follow_redirects=False)
            except (httpx.InvalidURL, httpx.UnsupportedProtocol) as exc:
                raise UnsafeDestination("Invalid redirect destination") from exc
            except httpx.TransportError as exc:
                reason = f"{type(exc).__name__}: {exc}"
            else:
                status = response.status_code
                if response.has_redirect_location:
                    return response
                if response.is_success and not _challenge(response):
                    return response
                reason = "CAPTCHA challenge" if response.is_success else f"HTTP {status}"
                delay = retry_delay(response.headers.get("retry-after"))
            if attempt == 3:
                raise SiteAccessError(f"{reason} after three attempts")
            # A provider's long cooldown must not tie up a worker or cause an early retry.
            if delay > 300:
                raise SiteAccessError(f"{reason}: provider cooldown exceeds worker wait limit")
            sleep(delay)
