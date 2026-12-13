#!/usr/bin/env python3
"""Django administrative entry point for the JobPostingTracker CRUD API."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def main() -> None:
    crud_api_dir = Path(__file__).resolve().parent
    repo_root = crud_api_dir.parents[1]
    for entry in (str(repo_root), str(crud_api_dir)):
        if entry not in sys.path:
            sys.path.insert(0, entry)

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")
    from django.core.management import execute_from_command_line

    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()
