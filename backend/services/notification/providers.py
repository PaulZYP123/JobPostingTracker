"""Pluggable email providers with idempotency-key support (V2 Step 3).

Supports:
- Resend HTTP API (`RESEND_API_KEY` + `EMAIL_FROM`) with native `Idempotency-Key` header.
- SMTP (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `EMAIL_FROM`) with stable `Message-ID`.
- Console + Local `.eml` Outbox (`ConsoleFileEmailProvider`) as zero-config default for local/VM testing.
"""

from __future__ import annotations

import os
import re
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage as StdEmailMessage
from pathlib import Path
from typing import Optional, Protocol

import httpx


class EmailDeliveryError(RuntimeError):
    """Definite failure before delivery succeeded (safe to retry)."""


class UncertainDeliveryError(RuntimeError):
    """Ambiguous failure (e.g., network timeout after transmit — may have been delivered)."""


@dataclass(frozen=True)
class OutboundEmail:
    digest_id: str
    to_email: str
    subject: str
    text_body: str
    html_body: str


@dataclass(frozen=True)
class SendResult:
    provider_name: str
    provider_message_id: str
    deduplicated: bool = False
    preview_path: Optional[str] = None
    accepted_at: Optional[int] = None


class EmailProvider(Protocol):
    name: str

    def send(self, message: OutboundEmail) -> SendResult: ...


class ConsoleFileEmailProvider:
    """Default local provider: prints emails line by line and writes .eml files with idempotency."""

    name = "console_outbox"

    def __init__(self, outbox_dir: str | Path) -> None:
        self.outbox_dir = Path(outbox_dir)
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        self._seen_keys: dict[str, str] = {}

    def send(self, message: OutboundEmail) -> SendResult:
        safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", message.digest_id)
        out_path = self.outbox_dir / f"{safe_id}.eml"
        provider_msg_id = f"outbox-{safe_id}"

        # Provider-side deduplication by stable digest_id
        if message.digest_id in self._seen_keys or out_path.exists():
            self._seen_keys[message.digest_id] = provider_msg_id
            return SendResult(
                provider_name=self.name,
                provider_message_id=provider_msg_id,
                deduplicated=True,
                preview_path=str(out_path),
                accepted_at=int(out_path.stat().st_mtime),
            )

        eml = _build_mime_message(
            message,
            from_email=os.getenv("EMAIL_FROM", "jobalerts@localhost"),
        )
        out_path.write_text(eml.as_string(), encoding="utf-8")
        self._seen_keys[message.digest_id] = provider_msg_id

        if not os.getenv("K_SERVICE"):
            print(
                f"=== EMAIL SENT [{self.name}] | digest_id={message.digest_id} | "
                f"to={message.to_email} | subject={message.subject!r} | file={out_path} ===",
                flush=True,
            )
        # Signed unsubscribe links belong only in the recipient's message.

        return SendResult(
            provider_name=self.name,
            provider_message_id=provider_msg_id,
            deduplicated=False,
            preview_path=str(out_path),
            accepted_at=int(out_path.stat().st_mtime),
        )


class ResendEmailProvider:
    """Resend REST API provider using native Idempotency-Key deduplication."""

    name = "resend"

    def __init__(self, api_key: str, from_email: str, timeout_seconds: float = 20.0) -> None:
        self.api_key = api_key
        self.from_email = from_email
        self.timeout_seconds = timeout_seconds

    def send(self, message: OutboundEmail) -> SendResult:
        try:
            resp = httpx.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Idempotency-Key": message.digest_id,
                    "Content-Type": "application/json",
                },
                json={
                    "from": self.from_email,
                    "to": [message.to_email],
                    "subject": message.subject,
                    "text": message.text_body,
                    "html": message.html_body,
                    "headers": {"X-Digest-ID": message.digest_id},
                },
                timeout=self.timeout_seconds,
            )
        except httpx.ReadTimeout as exc:
            raise UncertainDeliveryError(f"Resend read timeout after send: {exc}") from exc
        except httpx.HTTPError as exc:
            raise EmailDeliveryError(f"Resend request failed before delivery: {exc}") from exc

        if resp.status_code >= 500:
            raise EmailDeliveryError(f"Resend server error {resp.status_code}: {resp.text[:300]}")
        if resp.status_code >= 400:
            raise EmailDeliveryError(f"Resend rejected email {resp.status_code}: {resp.text[:300]}")

        data = resp.json()
        return SendResult(
            provider_name=self.name,
            provider_message_id=str(data.get("id") or message.digest_id),
        )


class SMTPEmailProvider:
    """Standard SMTP provider (supports TLS/STARTTLS, e.g., Gmail App Password, Mailtrap, Brevo)."""

    name = "smtp"

    def __init__(
        self,
        *,
        host: str,
        port: int,
        from_email: str,
        username: Optional[str] = None,
        password: Optional[str] = None,
        use_tls: bool = True,
        timeout_seconds: float = 20.0,
    ) -> None:
        self.host = host
        self.port = port
        self.from_email = from_email
        self.username = username
        self.password = password
        self.use_tls = use_tls
        self.timeout_seconds = timeout_seconds

    def send(self, message: OutboundEmail) -> SendResult:
        mime = _build_mime_message(message, from_email=self.from_email)
        msg_id = mime["Message-ID"]
        transmitting = False
        try:
            with smtplib.SMTP(self.host, self.port, timeout=self.timeout_seconds) as server:
                server.ehlo()
                if self.use_tls:
                    server.starttls()
                    server.ehlo()
                if self.username and self.password:
                    server.login(self.username, self.password)
                transmitting = True
                server.send_message(mime)
        except TimeoutError as exc:
            raise UncertainDeliveryError(f"SMTP timeout during send: {exc}") from exc
        except Exception as exc:
            if transmitting:
                raise UncertainDeliveryError(f"SMTP acceptance unconfirmed: {exc}") from exc
            raise EmailDeliveryError(f"SMTP delivery failed: {exc}") from exc

        return SendResult(
            provider_name=self.name,
            provider_message_id=str(msg_id),
        )


def build_default_provider(outbox_dir: Path) -> EmailProvider:
    """Select Resend -> SMTP -> ConsoleFileEmailProvider based on environment configuration."""
    resend_key = os.getenv("RESEND_API_KEY")
    from_email = os.getenv("EMAIL_FROM", "jobalerts@localhost")
    if resend_key:
        return ResendEmailProvider(api_key=resend_key, from_email=from_email)

    smtp_host = os.getenv("SMTP_HOST")
    if smtp_host:
        return SMTPEmailProvider(
            host=smtp_host,
            port=int(os.getenv("SMTP_PORT", "587")),
            from_email=from_email,
            username=os.getenv("SMTP_USER"),
            password=os.getenv("SMTP_PASSWORD"),
            use_tls=os.getenv("SMTP_USE_TLS", "true").lower() != "false",
        )

    return ConsoleFileEmailProvider(outbox_dir=outbox_dir)


def _build_mime_message(message: OutboundEmail, *, from_email: str) -> StdEmailMessage:
    mime = StdEmailMessage()
    safe_domain = from_email.split("@")[-1] if "@" in from_email else "jobalerts.local"
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "-", message.digest_id)
    mime["From"] = from_email
    mime["To"] = message.to_email
    mime["Subject"] = message.subject
    mime["Message-ID"] = f"<{safe_id}@{safe_domain}>"
    mime["X-Digest-ID"] = message.digest_id
    mime["X-Idempotency-Key"] = message.digest_id
    mime.set_content(message.text_body)
    mime.add_alternative(message.html_body, subtype="html")
    return mime
