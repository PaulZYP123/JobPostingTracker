"""Minimal stateless Django settings for the JobPostingTracker CRUD API (DRF)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv


CRUD_API_DIR = Path(__file__).resolve().parent
REPO_ROOT = CRUD_API_DIR.parents[1]

for entry in (str(REPO_ROOT), str(CRUD_API_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

load_dotenv(REPO_ROOT / ".env")

SECRET_KEY = os.getenv(
    "DJANGO_SECRET_KEY",
    "jobalerts-crud-api-stateless-dev-key-change-in-production",
)
DEBUG = os.getenv("DJANGO_DEBUG", "false").strip().lower() in ("1", "true", "yes")
ALLOWED_HOSTS = [
    h.strip() for h in os.getenv("DJANGO_ALLOWED_HOSTS", "*").split(",") if h.strip()
] or ["*"]

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "rest_framework",
]

MIDDLEWARE = [
    "django.middleware.common.CommonMiddleware",
]

ROOT_URLCONF = "urls"
WSGI_APPLICATION = "wsgi.application"
APPEND_SLASH = False
USE_TZ = True
TIME_ZONE = os.getenv("SCHEDULER_TIMEZONE", "UTC")

# Application data is accessed directly via databases.users & databases.subscriptions repositories.
DATABASES: dict[str, dict[str, str]] = {}

REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": [
        "renderers.PrettyJSONRenderer",
    ],
    "DEFAULT_PARSER_CLASSES": [
        "rest_framework.parsers.JSONParser",
    ],
    "DEFAULT_AUTHENTICATION_CLASSES": [],
    "DEFAULT_PERMISSION_CLASSES": [],
    "UNAUTHENTICATED_USER": None,
    "UNAUTHENTICATED_TOKEN": None,
}
