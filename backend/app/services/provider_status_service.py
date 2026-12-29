"""Read-only public provider status feed aggregation for admin operations.

The feed URLs are fixed to an allowlist of public HTTPS status hosts. Optional
environment overrides may point at another URL on the same allowlisted host
(``PROVIDER_STATUS_FEED_<KEY>`` or ``PROVIDER_STATUS_URL_<KEY>``) but are
validated before use. Requests never carry credentials, customer data or
operator headers, and responses contain only sanitized operational metadata.

Failures (timeouts, non-200 responses, oversized bodies or malformed JSON) are
isolated per provider and degrade to ``unknown``. The aggregated snapshot is
cached in-process and best-effort in Redis to avoid hammering upstream feeds.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..core import redis as redis_core
from ..core.logging import get_logger

logger = get_logger(__name__)

CACHE_TTL_SECONDS = 60
REDIS_CACHE_KEY = "latexy:admin:provider_status:v1"
FEED_TIMEOUT_SECONDS = 3.0
MAX_FEED_BYTES = 256 * 1024
MAX_INCIDENTS_PER_PROVIDER = 5
MAX_TITLE_LENGTH = 180
USER_AGENT = "Latexy-AdminProviderStatus/1.0"

PUBLIC_FEED_HEADERS = {
    "Accept": "application/json",
    "User-Agent": USER_AGENT,
}

ALLOWED_STATUSES = frozenset(
    {"operational", "degraded", "outage", "maintenance", "unknown"}
)

_STATUS_RANK = {
    "operational": 0,
    "maintenance": 1,
    "unknown": 2,
    "degraded": 3,
    "outage": 4,
}

_STATUS_WORDS = {
    "operational": "operational",
    "ok": "operational",
    "up": "operational",
    "none": "operational",
    "healthy": "operational",
    "available": "operational",
    "normal": "operational",
    "all systems operational": "operational",
    "degraded": "degraded",
    "degraded performance": "degraded",
    "minor": "degraded",
    "partial outage": "degraded",
    "performance issues": "degraded",
    "warning": "degraded",
    "outage": "outage",
    "major": "outage",
    "major outage": "outage",
    "critical": "outage",
    "down": "outage",
    "unavailable": "outage",
    "downtime": "outage",
    "maintenance": "maintenance",
    "under maintenance": "maintenance",
    "scheduled": "maintenance",
    "scheduled maintenance": "maintenance",
}

# Fixed provider map in display order. Dodo and Neon do not expose a confirmed
# simple public JSON feed; they remain unknown/feed_unavailable unless an
# operator supplies a validated allowlisted JSON URL.
PROVIDERS: tuple[dict[str, Any], ...] = (
    {
        "key": "dodo",
        "name": "Dodo Payments",
        "page_url": "https://status.dodopayments.com/",
        "feed_url": None,
        "allowed_hosts": frozenset({"status.dodopayments.com"}),
        "adapter": "generic",
        "malformed_detail": "feed_unavailable",
    },
    {
        "key": "modal",
        "name": "Modal",
        "page_url": "https://status.modal.com/",
        "feed_url": "https://status.modal.com/index.json",
        "allowed_hosts": frozenset({"status.modal.com"}),
        "adapter": "modal",
        "malformed_detail": "unavailable",
    },
    {
        "key": "neon",
        "name": "Neon",
        "page_url": "https://neonstatus.com/",
        "feed_url": None,
        "allowed_hosts": frozenset({"neonstatus.com", "www.neonstatus.com"}),
        "adapter": "generic",
        "malformed_detail": "feed_unavailable",
    },
    {
        "key": "upstash",
        "name": "Upstash",
        "page_url": "https://status.upstash.com/",
        "feed_url": "https://status.upstash.com/api/v2/summary.json",
        "allowed_hosts": frozenset({"status.upstash.com"}),
        "adapter": "statuspage",
        "malformed_detail": "unavailable",
    },
    {
        "key": "resend",
        "name": "Resend",
        "page_url": "https://resend-status.com/",
        "feed_url": "https://resend-status.com/api/v2/summary.json",
        "allowed_hosts": frozenset({"resend-status.com", "www.resend-status.com"}),
        "adapter": "statuspage",
        "malformed_detail": "unavailable",
    },
)

_cache: tuple[float, dict[str, Any]] | None = None
_last_success: dict[str, str] = {}


def reset_provider_status_cache() -> None:
    """Test/operator seam: discard cached provider status snapshots."""
    global _cache
    _cache = None
    _last_success.clear()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_text(value: Any, *, max_length: int = MAX_TITLE_LENGTH) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(
        "".join(ch if ch.isprintable() else " " for ch in value).split()
    )
    if not cleaned:
        return None
    return cleaned[:max_length]


def _normalize_status(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(
        value.strip().lower().replace("_", " ").replace("-", " ").split()
    )
    if not normalized:
        return None
    return _STATUS_WORDS.get(normalized)


def _worst_status(statuses: list[str]) -> str | None:
    known = [status for status in statuses if status in _STATUS_RANK]
    if not known:
        return None
    return max(known, key=lambda status: _STATUS_RANK[status])


def _safe_timestamp(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or len(raw) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _safe_public_url(candidate: Any, provider: dict[str, Any]) -> str:
    fallback = str(provider["page_url"])
    if not isinstance(candidate, str):
        return fallback
    value = candidate.strip()
    if not value or len(value) > 500:
        return fallback
    if any(ch.isspace() or ord(ch) < 32 for ch in value) or "\\" in value:
        return fallback
    try:
        parts = urlsplit(value)
    except ValueError:
        return fallback
    if parts.scheme.lower() != "https":
        return fallback
    host = (parts.hostname or "").lower()
    if host not in provider["allowed_hosts"]:
        return fallback
    if parts.username or parts.password:
        return fallback
    try:
        port = parts.port
    except ValueError:
        return fallback
    if port not in (None, 443):
        return fallback
    return value


def _incident_status(value: Any) -> str:
    if not isinstance(value, str):
        return "unknown"
    cleaned = re.sub(r"[^a-z0-9_]", "", value.strip().lower().replace(" ", "_").replace("-", "_"))
    return cleaned[:32] or "unknown"


def _incident(
    provider: dict[str, Any],
    *,
    title: Any,
    url: Any,
    status: Any,
    updated_at: Any,
) -> dict[str, Any] | None:
    clean_title = _clean_text(title)
    if not clean_title:
        return None
    return {
        "title": clean_title,
        "url": _safe_public_url(url, provider),
        "status": _incident_status(status),
        "updated_at": _safe_timestamp(updated_at),
    }


def _append_incident(
    incidents: list[dict[str, Any]],
    seen: set[tuple[str, str]],
    incident: dict[str, Any] | None,
) -> None:
    if incident is None or len(incidents) >= MAX_INCIDENTS_PER_PROVIDER:
        return
    marker = (incident["title"], incident["url"])
    if marker in seen:
        return
    seen.add(marker)
    incidents.append(incident)


def _collect_incidents(
    provider: dict[str, Any],
    items: Any,
    *,
    include_resolved: bool,
) -> list[dict[str, Any]]:
    incidents: list[dict[str, Any]] = []
    if not isinstance(items, list):
        return incidents
    seen: set[tuple[str, str]] = set()
    for item in items:
        if len(incidents) >= MAX_INCIDENTS_PER_PROVIDER:
            break
        if not isinstance(item, dict):
            continue
        raw_status = item.get("status")
        normalized_incident_status = _incident_status(raw_status)
        if not include_resolved and normalized_incident_status in {
            "resolved",
            "completed",
            "postmortem",
            "cancelled",
        }:
            continue
        updated = (
            item.get("updated_at")
            or item.get("created_at")
            or item.get("starts_at")
            or item.get("scheduled_for")
        )
        incident = _incident(
            provider,
            title=item.get("title") or item.get("name"),
            url=item.get("url") or item.get("shortlink"),
            status=raw_status,
            updated_at=updated,
        )
        _append_incident(incidents, seen, incident)
    return incidents


def _parse_statuspage(
    payload: dict[str, Any], provider: dict[str, Any]
) -> tuple[str, list[dict[str, Any]]] | None:
    status_value = payload.get("status")
    indicator: Any = None
    if isinstance(status_value, dict):
        indicator = status_value.get("indicator")
        if indicator is None:
            # Some Statuspage-compatible feeds only expose the human summary.
            description = status_value.get("description")
            if isinstance(description, str):
                lowered = description.strip().lower()
                if lowered == "all systems operational":
                    indicator = "none"
    elif isinstance(status_value, str):
        indicator = status_value

    components = payload.get("components")
    component_statuses: list[str] = []
    if isinstance(components, list):
        for component in components:
            if not isinstance(component, dict):
                continue
            normalized = _normalize_status(component.get("status"))
            if normalized is not None:
                component_statuses.append(normalized)

    observed = _normalize_status(indicator)
    derived = _worst_status(component_statuses)
    if observed is None:
        status = derived
    elif derived is None:
        status = observed
    else:
        status = _worst_status([observed, derived])

    if status is None:
        return None

    incidents = _collect_incidents(provider, payload.get("incidents"), include_resolved=False)
    seen = {(incident["title"], incident["url"]) for incident in incidents}
    for item in _collect_incidents(
        provider, payload.get("scheduled_maintenances"), include_resolved=False
    ):
        _append_incident(incidents, seen, item)
    return status, incidents


def _parse_modal(
    payload: dict[str, Any], provider: dict[str, Any]
) -> tuple[str, list[dict[str, Any]]] | None:
    data = payload.get("data")
    attributes = data.get("attributes") if isinstance(data, dict) else None
    aggregate_state: Any = None
    if isinstance(attributes, dict):
        aggregate_state = attributes.get("aggregate_state")
    if aggregate_state is None:
        aggregate_state = payload.get("aggregate_state")
    if aggregate_state is None:
        status_value = payload.get("status")
        if isinstance(status_value, str):
            aggregate_state = status_value

    included = payload.get("included")
    if not isinstance(included, list):
        included = []

    resource_statuses: list[str] = []
    incidents: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in included:
        if not isinstance(item, dict):
            continue
        item_attributes = item.get("attributes")
        if not isinstance(item_attributes, dict):
            continue
        item_type = item.get("type")
        if item_type == "status_page_resource":
            normalized = _normalize_status(item_attributes.get("status"))
            if normalized is not None:
                resource_statuses.append(normalized)
        elif item_type == "status_report":
            report_state = item_attributes.get("aggregate_state")
            if _incident_status(report_state) in {
                "resolved",
                "completed",
                "cancelled",
            }:
                continue
            incident = _incident(
                provider,
                title=item_attributes.get("title") or item_attributes.get("name"),
                url=item_attributes.get("url"),
                status=report_state,
                updated_at=item_attributes.get("starts_at")
                or item_attributes.get("updated_at"),
            )
            _append_incident(incidents, seen, incident)

    resources = payload.get("resources")
    if isinstance(resources, list):
        for resource in resources:
            if not isinstance(resource, dict):
                continue
            normalized = _normalize_status(resource.get("status"))
            if normalized is not None:
                resource_statuses.append(normalized)

    observed = _normalize_status(aggregate_state)
    derived = _worst_status(resource_statuses)
    if observed is None:
        status = derived
    elif derived is None:
        status = observed
    else:
        status = _worst_status([observed, derived])

    for item in _collect_incidents(provider, payload.get("incidents"), include_resolved=False):
        _append_incident(incidents, seen, item)

    if status is None:
        return None
    return status, incidents


def _parse_generic(
    payload: dict[str, Any], provider: dict[str, Any]
) -> tuple[str, list[dict[str, Any]]] | None:
    data = payload.get("data")
    if isinstance(data, dict) and isinstance(data.get("attributes"), dict):
        attributes = data["attributes"]
        if "aggregate_state" in attributes or isinstance(payload.get("included"), list):
            return _parse_modal(payload, provider)
    if isinstance(payload.get("status"), dict) or isinstance(payload.get("components"), list):
        return _parse_statuspage(payload, provider)

    status_value = (
        payload.get("status")
        if isinstance(payload.get("status"), str)
        else payload.get("aggregate_state")
        or payload.get("state")
        or payload.get("level")
    )
    status = _normalize_status(status_value)
    if status is None:
        return None
    incidents = _collect_incidents(provider, payload.get("incidents"), include_resolved=False)
    return status, incidents


def _parse_feed(
    payload: dict[str, Any], provider: dict[str, Any]
) -> tuple[str, list[dict[str, Any]]] | None:
    adapter = provider.get("adapter")
    if adapter == "statuspage":
        return _parse_statuspage(payload, provider)
    if adapter == "modal":
        return _parse_modal(payload, provider)
    return _parse_generic(payload, provider)


def _feed_override_env(provider_key: str) -> str | None:
    upper = provider_key.upper()
    for name in (
        f"PROVIDER_STATUS_FEED_{upper}",
        f"PROVIDER_STATUS_URL_{upper}",
    ):
        raw = (os.environ.get(name) or "").strip()
        if raw:
            return raw
    return None


def _resolve_feed_url(provider: dict[str, Any]) -> str | None:
    override = _feed_override_env(provider["key"])
    if override is None:
        configured = provider.get("feed_url")
        return str(configured) if configured else None
    # Overrides are validated with the same HTTPS/allowlist rules as incident links.
    candidate = _safe_public_url_checked(override, provider)
    if candidate is None:
        return None
    return candidate


def _safe_public_url_checked(candidate: str, provider: dict[str, Any]) -> str | None:
    url = _safe_public_url(candidate, provider)
    if url == provider["page_url"]:
        # _safe_public_url falls back to the page URL; distinguish a literal
        # page URL override from a rejected candidate by re-checking.
        if candidate.strip().rstrip("/") != str(provider["page_url"]).rstrip("/"):
            return None
    return url


def _unknown_provider(
    provider: dict[str, Any],
    *,
    checked_at: str,
    detail: str,
) -> dict[str, Any]:
    return {
        "key": provider["key"],
        "name": provider["name"],
        "status": "unknown",
        "last_checked": checked_at,
        "last_success": _last_success.get(provider["key"]),
        "source_url": provider["page_url"],
        "incidents": [],
        "detail": detail,
    }


async def _read_bounded_body(
    response: Any, *, provider_key: str
) -> bytes | None:
    status_code = getattr(response, "status_code", None)
    if status_code != 200:
        return None
    headers = getattr(response, "headers", {}) or {}
    content_length = None
    try:
        content_length = headers.get("content-length")
    except Exception:
        content_length = None
    if content_length is not None:
        try:
            if int(content_length) > MAX_FEED_BYTES:
                return None
        except (TypeError, ValueError):
            pass

    total = 0
    chunks: list[bytes] = []
    iterator = getattr(response, "aiter_bytes", None)
    if callable(iterator):
        async for chunk in iterator():
            if not isinstance(chunk, (bytes, bytearray)):
                return None
            total += len(chunk)
            if total > MAX_FEED_BYTES:
                logger.warning(
                    "Provider status feed exceeded size limit",
                    extra={"provider": provider_key, "error_type": "OversizedFeed"},
                )
                return None
            chunks.append(bytes(chunk))
        return b"".join(chunks)

    content = getattr(response, "content", b"")
    if not isinstance(content, (bytes, bytearray)) or len(content) > MAX_FEED_BYTES:
        return None
    return bytes(content)


async def _fetch_body(
    client: Any, url: str, *, provider_key: str
) -> bytes | None:
    try:
        async with asyncio.timeout(FEED_TIMEOUT_SECONDS):
            stream = getattr(client, "stream", None)
            if callable(stream):
                async with stream("GET", url) as response:
                    return await _read_bounded_body(response, provider_key=provider_key)
            response = await client.get(url)
            return await _read_bounded_body(response, provider_key=provider_key)
    except Exception as exc:
        # Never log exception text: transport errors can embed URLs or headers.
        logger.warning(
            "Provider status feed unavailable",
            extra={"provider": provider_key, "error_type": type(exc).__name__},
        )
        return None


async def _check_provider(
    client: Any,
    provider: dict[str, Any],
    feed_url: str | None,
) -> dict[str, Any]:
    checked_at = _now_iso()
    if feed_url is None:
        return _unknown_provider(
            provider, checked_at=checked_at, detail="feed_unavailable"
        )

    body = await _fetch_body(client, feed_url, provider_key=provider["key"])
    if body is None:
        return _unknown_provider(
            provider, checked_at=checked_at, detail="unavailable"
        )

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        payload = None
    if not isinstance(payload, dict):
        return _unknown_provider(
            provider,
            checked_at=checked_at,
            detail=str(provider.get("malformed_detail") or "unavailable"),
        )

    parsed = _parse_feed(payload, provider)
    if parsed is None:
        return _unknown_provider(
            provider,
            checked_at=checked_at,
            detail=str(provider.get("malformed_detail") or "unavailable"),
        )

    status, incidents = parsed
    if status not in ALLOWED_STATUSES:
        status = "unknown"
    if status == "unknown":
        return _unknown_provider(
            provider, checked_at=checked_at, detail="unavailable"
        )

    _last_success[provider["key"]] = checked_at
    return {
        "key": provider["key"],
        "name": provider["name"],
        "status": status,
        "last_checked": checked_at,
        "last_success": checked_at,
        "source_url": provider["page_url"],
        "incidents": incidents,
    }


async def _build_snapshot() -> dict[str, Any]:
    resolved = [
        (provider, _resolve_feed_url(provider)) for provider in PROVIDERS
    ]
    if any(feed_url for _, feed_url in resolved):
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(FEED_TIMEOUT_SECONDS),
            follow_redirects=False,
            headers=dict(PUBLIC_FEED_HEADERS),
        )
        async with client:
            providers = await asyncio.gather(
                *(
                    _check_provider(client, provider, feed_url)
                    for provider, feed_url in resolved
                )
            )
    else:
        providers = [
            _unknown_provider(
                provider, checked_at=_now_iso(), detail="feed_unavailable"
            )
            for provider, _ in resolved
        ]

    return {
        "generated_at": _now_iso(),
        "cached": False,
        "providers": list(providers),
    }


def _active_redis_cache_client() -> Any | None:
    client = getattr(redis_core, "redis_cache_client", None)
    if client is not None:
        return client
    manager = getattr(redis_core, "redis_manager", None)
    return getattr(manager, "redis_cache_client", None) if manager is not None else None


async def _read_redis_snapshot() -> dict[str, Any] | None:
    client = _active_redis_cache_client()
    if client is None:
        return None
    try:
        raw = await asyncio.wait_for(client.get(REDIS_CACHE_KEY), timeout=0.5)
    except Exception:
        return None
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("providers"), list):
        return None
    return payload


async def _write_redis_snapshot(snapshot: dict[str, Any]) -> None:
    client = _active_redis_cache_client()
    if client is None:
        return
    try:
        await asyncio.wait_for(
            client.set(
                REDIS_CACHE_KEY,
                json.dumps(snapshot, separators=(",", ":")),
                ex=CACHE_TTL_SECONDS,
            ),
            timeout=0.5,
        )
    except Exception:
        return


async def get_provider_statuses() -> dict[str, Any]:
    """Return the cached read-only provider status snapshot."""
    global _cache
    now = time.monotonic()
    if _cache is not None and now - _cache[0] < CACHE_TTL_SECONDS:
        return {**_cache[1], "cached": True}

    redis_snapshot = await _read_redis_snapshot()
    if redis_snapshot is not None:
        return {**redis_snapshot, "cached": True}

    snapshot = await _build_snapshot()
    _cache = (time.monotonic(), snapshot)
    await _write_redis_snapshot(snapshot)
    return snapshot
