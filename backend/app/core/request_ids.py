"""Strict request-id validation helpers.

Client-supplied correlation ids are untrusted input. Only canonical UUID
strings are accepted for correlation ids that are echoed, persisted in audit
logs or included in rate-limit metrics/log links. Everything else is replaced
with a server-generated UUID and never persisted.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

_UUID_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def canonical_uuid(value: Any) -> str | None:
    """Return the canonical lowercase UUID string, or ``None`` if invalid."""
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or not _UUID_PATTERN.fullmatch(candidate):
        return None
    if candidate in {".", ".."}:
        return None
    try:
        return str(uuid.UUID(candidate)).lower()
    except (ValueError, AttributeError):
        return None


def new_request_id() -> str:
    """Generate a server-controlled canonical UUID request id."""
    return str(uuid.uuid4()).lower()
