"""Private discovery and recovery services. Deploy each role with its own invoker."""
import json
import os
import re
from functools import lru_cache

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")
django.setup()

from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from discovery import DiscoveryWorkflow
from discovery_queue import Operations
from gateway_auth import GatewayAuthError, GoogleOIDCTokenVerifier


@lru_cache(maxsize=1)
def workflow():
    sites = SubscriptionRepository()
    return DiscoveryWorkflow(user_repo=UserRepository(), sub_repo=sites, operations=Operations(sites.config))


def application(environ, start_response):
    def respond(status):
        start_response(status, [("Content-Length", "0")])
        return [b""]

    sweep = os.getenv("DISCOVERY_ROLE") == "sweep"
    prefix = "SWEEP" if sweep else "DISCOVERY"
    if environ["PATH_INFO"] != ("/sweep" if sweep else "/execute"):
        return respond("404 Not Found")
    if environ["REQUEST_METHOD"] != "POST":
        return respond("405 Method Not Allowed")
    verifier = GoogleOIDCTokenVerifier(
        expected_audiences=[os.environ[prefix + "_URL"]],
        expected_service_account=os.environ[prefix + "_INVOKER"],
    )
    try:
        verifier.verify_bearer_token(environ.get("HTTP_AUTHORIZATION"))
    except GatewayAuthError:
        return respond("401 Unauthorized")
    if sweep:
        workflow().store.sweep()
    else:
        try:
            size = int(environ.get("CONTENT_LENGTH") or 0)
            if not 0 < size <= 1024:
                raise ValueError
            key = json.loads(environ["wsgi.input"].read(size))["id"]
            if not re.fullmatch(r"disc_[0-9a-f]{16,32}", key):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            return respond("400 Bad Request")
        worker = workflow()
        worker.store.execute(key, worker._run_task)
    return respond("204 No Content")
