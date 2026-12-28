"""Keep a Redis consumer alive independently of HTTP requests on Cloud Run."""
import os

from wsgi import application as django_application  # Initialize Django before importing URLs.
from urls import stream_transport, stream_worker

if not os.environ.get("DISCOVERY_QUEUE") or stream_worker is None:
    raise RuntimeError("Consumer requires queued discovery and an enabled stream worker")


def application(environ, start_response):
    if environ["PATH_INFO"] != "/health":
        status = "404 Not Found"
    elif stream_transport.ping():
        status = "204 No Content"
    else:
        status = "503 Service Unavailable"
    start_response(status, [("Content-Length", "0")])
    return [b""]
