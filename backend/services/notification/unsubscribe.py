"""Signed, email-bound confirmation links shared by the sender and Django."""
import hashlib
import os
import time
from urllib.parse import urlencode, urlsplit

from django.core.signing import BadSignature, Signer
from django.http import HttpResponse
from django.middleware.csrf import get_token
from django.utils.html import format_html
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods


def _signer():
    secret = os.environ.get("EMAIL_UNSUBSCRIBE_SECRET", "")
    if len(secret.encode()) < 32:
        raise RuntimeError("EMAIL_UNSUBSCRIBE_SECRET must contain at least 32 bytes")
    return Signer(key=secret, salt="job-alerts.unsubscribe.v1", fallback_keys=[])


def _address(user):
    return hashlib.sha256(user["email"].encode()).hexdigest()


def unsubscribe_url(user, created_at):
    base = os.environ.get("EMAIL_UNSUBSCRIBE_URL", "")
    parts = urlsplit(base)
    if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment or parts.username:
        raise RuntimeError("Configure EMAIL_UNSUBSCRIBE_URL with the public HTTPS confirmation endpoint")
    token = _signer().sign_object([user["id"], _address(user), created_at])
    return base + "?" + urlencode({"token": token})


@never_cache
@require_http_methods(["GET", "POST"])
def confirmation(request, user_repo):
    token = (request.POST if request.method == "POST" else request.GET).get("token", "")
    # Preserve the form POST's Origin for Django CSRF without leaking the signed query.
    headers = {"Referrer-Policy": "strict-origin", "X-Robots-Tag": "noindex"}
    try:
        uid, address, issued = _signer().unsign_object(token)
        user = user_repo.get_user(uid)
        if not user or address != _address(user) or not 0 <= time.time() - issued <= 30 * 86400:
            raise BadSignature()
    except (BadSignature, ValueError, TypeError):
        return HttpResponse("Invalid or expired link. Manage alerts in your dashboard.", status=400, headers=headers)
    if request.method == "POST":
        user_repo.update_user(uid, notification_turned_on=False)
        return HttpResponse("Email alerts are off. Re-enable them in your dashboard.", headers=headers)
    return HttpResponse(format_html(
        '<title>Email alerts</title><h1>Turn off all job alerts?</h1>'
        '<p>Your company subscriptions will be kept.</p><form method="post" action="{}">'
        '<input type="hidden" name="csrfmiddlewaretoken" value="{}">'
        '<input type="hidden" name="token" value="{}"><button>Unsubscribe</button></form>',
        request.path.removeprefix("/gateway"),
        get_token(request), token), headers=headers)
