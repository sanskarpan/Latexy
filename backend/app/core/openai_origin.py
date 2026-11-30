"""Outbound OpenAI origin selection for platform vs BYOK credentials.

The OpenAI SDK falls back to the process-level ``OPENAI_BASE_URL`` environment
variable when ``base_url`` is omitted. That variable is the PLATFORM key's
OpenAI-compatible proxy (for example Gemini), so omitting it for a user's BYOK
key leaks that key to a third party the user did not choose.

Every OpenAI client construction site must pass ``base_url`` explicitly. Use
this module so the decision exists in one place:

* BYOK key -> official OpenAI endpoint, always.
* Platform key -> ``settings.OPENAI_BASE_URL`` when configured, otherwise the
  official OpenAI endpoint.

Key comparisons use ``hmac.compare_digest`` and neither key is ever logged.
"""

from __future__ import annotations

import hmac
from typing import Optional

from .config import settings

OFFICIAL_OPENAI_BASE_URL = "https://api.openai.com/v1"


def _configured_platform_base_url() -> str:
    configured = getattr(settings, "OPENAI_BASE_URL", "")
    if not isinstance(configured, str):
        return OFFICIAL_OPENAI_BASE_URL
    return configured.strip() or OFFICIAL_OPENAI_BASE_URL


def is_platform_openai_key(api_key: Optional[str]) -> bool:
    """Return True only when ``api_key`` is exactly the configured platform key.

    ``hmac.compare_digest`` keeps the comparison constant-time. Empty values are
    never considered a match so an unset platform key cannot classify a blank
    credential as platform-owned.
    """
    platform_key = getattr(settings, "OPENAI_API_KEY", "")
    if not isinstance(api_key, str) or not isinstance(platform_key, str):
        return False
    if not api_key or not platform_key:
        return False
    return hmac.compare_digest(api_key.encode("utf-8"), platform_key.encode("utf-8"))


def resolve_openai_base_url(
    api_key: Optional[str],
    *,
    platform_key: Optional[bool] = None,
) -> str:
    """Return the only base URL an OpenAI client may use for this credential.

    ``platform_key`` lets callers that already know a credential's provenance
    (for example an ai_routes ``ResolvedAIKey.byok`` flag) avoid re-comparing the
    secret. When omitted, the key is compared against the configured platform
    key. BYOK credentials never receive the platform base URL.
    """
    if platform_key is None:
        platform_key = is_platform_openai_key(api_key)
    if platform_key:
        return _configured_platform_base_url()
    return OFFICIAL_OPENAI_BASE_URL
