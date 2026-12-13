"""Standard Django WSGI entrypoint for the CRUD API service (port 8002)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from django.core.wsgi import get_wsgi_application


CRUD_API_DIR = Path(__file__).resolve().parent
REPO_ROOT = CRUD_API_DIR.parents[1]
for entry in (str(REPO_ROOT), str(CRUD_API_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")

application = get_wsgi_application()
