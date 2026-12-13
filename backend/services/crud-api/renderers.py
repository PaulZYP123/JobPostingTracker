"""Pretty-printed JSON renderer matching the existing CRUD API response format."""

from __future__ import annotations

import json
from typing import Any

from rest_framework.renderers import JSONRenderer


class PrettyJSONRenderer(JSONRenderer):
    """Render UTF-8 JSON with 2-space indentation and a trailing newline."""

    charset = "utf-8"

    def render(
        self,
        data: Any,
        accepted_media_type: str | None = None,
        renderer_context: dict[str, Any] | None = None,
    ) -> bytes:
        if data is None:
            return b""
        return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
