"""Read-only public provider status feed aggregation for admin operations.

The feed URLs are fixed to an allowlist of public HTTPS status hosts. Optional
environment overrides may point at another URL on the same allowlisted host
(``PROVIDER_STATUS_FEED_<KEY>`` or the legacy alias ``PROVIDER_STATUS_URL_<KEY>``)
but are validated before use. Requests never carry credentials, customer data or
operator headers, and responses contain only sanitized operational metadata.

Failures (timeouts, non-200 responses, oversized bodies, malformed feeds or
parser edge cases) are isolated per provider and degrade to ``unknown``. The
aggregated snapshot is cached in-process and best-effort in Redis to avoid
hammering upstream feeds; fresh Redis snapshots hydrate the local cache, stale
local snapshots are served immediately while one bounded background refresh
runs, and concurrent cold-cache callers coalesce onto a single refresh.
Last-success timestamps are persisted separately in Redis so a process restart
does not lose them while upstream is down.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit
from xml.etree.ElementTree import ParseError

import httpx
from defusedxml import ElementTree as DefusedElementTree
from defusedxml.common import DefusedXmlException

from ..core import redis as redis_core
from ..core.logging import get_logger

logger = get_logger(__name__)

CACHE_TTL_SECONDS = 60
STALE_TTL_SECONDS = 300
REFRESH_TIMEOUT_SECONDS = 10.0
REDIS_CACHE_KEY = "latexy:admin:provider_status:v1"
REDIS_LAST_SUCCESS_KEY = "latexy:admin:provider_status:last_success:v1"
LAST_SUCCESS_TTL_SECONDS = 7 * 24 * 60 * 60
FEED_TIMEOUT_SECONDS = 3.0
MAX_FEED_BYTES = 256 * 1024
MAX_INCIDENTS_PER_PROVIDER = 5
MAX_SCHEDULED_MAINTENANCES_PER_PROVIDER = 5
MAX_FEED_ITEMS = 200
MAX_TITLE_LENGTH = 180
MAX_URL_LENGTH = 500
USER_AGENT = "Latexy-AdminProviderStatus/1.0"

PUBLIC_FEED_HEADERS = {
    "Accept": "application/json, application/rss+xml, application/xml, text/xml;q=0.9",
    "User-Agent": USER_AGENT,
}

ALLOWED_STATUSES = frozenset({"operational", "degraded", "outage", "maintenance", "unknown"})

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
    "partial service disruption": "degraded",
    "performance issues": "degraded",
    "warning": "degraded",
    "outage": "outage",
    "major": "outage",
    "major outage": "outage",
    "critical": "outage",
    "down": "outage",
    "unavailable": "outage",
    "downtime": "outage",
    "service disruption": "outage",
    "maintenance": "maintenance",
    "under maintenance": "maintenance",
    "planned maintenance": "maintenance",
    "scheduled": "maintenance",
    "scheduled maintenance": "maintenance",
}

_STATUSIO_CODES = {
    100: "operational",
    200: "maintenance",
    300: "degraded",
    400: "degraded",
    500: "outage",
    600: "degraded",
}

# Fixed provider map in display order. Every provider has a real public feed:
# Modal/Upstash/Resend JSON, Neon Status.io JSON, and Dodo RSS (which reports
# incident history rather than a current status, so it stays unknown with
# incident links instead of inferring operational from an empty/old feed).
PROVIDERS: tuple[dict[str, Any], ...] = (
    {
        "key": "dodo",
        "name": "Dodo Payments",
        "page_url": "https://status.dodopayments.com/",
        "feed_url": "https://status.dodopayments.com/rss",
        "allowed_hosts": frozenset({"status.dodopayments.com"}),
        "adapter": "rss",
        "malformed_detail": "unavailable",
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
        "feed_url": "https://api.status.io/1.0/status/6878fc85709daa75be6c7e3c",
        "allowed_hosts": frozenset({"neonstatus.com", "www.neonstatus.com", "api.status.io"}),
        "adapter": "statusio",
        "malformed_detail": "unavailable",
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
_refresh_lock = asyncio.Lock()
_refresh_task: asyncio.Task[None] | None = None


def _monotonic() -> float:
    return time.monotonic()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def reset_provider_status_cache() -> None:
    """Test/operator seam: discard cached provider status snapshots."""
    global _cache, _refresh_task
    _cache = None
    _last_success.clear()
    task = _refresh_task
    _refresh_task = None
    if task is not None and not task.done():
        try:
            task.cancel()
        except Exception:
            pass


def _now_iso() -> str:
    return _utcnow().isoformat()


def _clean_text(value: Any, *, max_length: int = MAX_TITLE_LENGTH) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    except Exception:
        return None
    if not cleaned:
        return None
    return cleaned[:max_length]


def _normalize_status(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        normalized = " ".join(value.strip().lower().replace("_", " ").replace("-", " ").split())
    except Exception:
        return None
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
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        # Reject pathological dates such as year 0001 or far-future values
        # that can overflow timezone conversion or confuse operators.
        if parsed.year < 1970 or parsed.year > 2100:
            return None
        return parsed.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _safe_rss_timestamp(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or len(raw) > 128:
        return None
    try:
        parsed = parsedate_to_datetime(raw)
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        if parsed.year < 1970 or parsed.year > 2100:
            return None
        return parsed.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError, IndexError):
        return None


def _validate_public_url(candidate: Any, provider: dict[str, Any]) -> str | None:
    """Return a safe allowlisted HTTPS URL or None.

    Rejects control characters, whitespace, backslashes, non-printable text and
    lone surrogates so downstream JSON serialization can never fail.
    """
    if not isinstance(candidate, str):
        return None
    value = candidate.strip()
    if not value or len(value) > MAX_URL_LENGTH:
        return None
    try:
        if not value.isprintable():
            return None
        if any(ch.isspace() or ord(ch) < 32 for ch in value) or "\\" in value:
            return None
        parts = urlsplit(value)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        username = parts.username
        password = parts.password
        port = parts.port
    except (ValueError, UnicodeError):
        return None
    if scheme != "https":
        return None
    if host not in provider["allowed_hosts"]:
        return None
    if username or password:
        return None
    if port not in (None, 443):
        return None
    return value


def _safe_public_url(candidate: Any, provider: dict[str, Any]) -> str:
    validated = _validate_public_url(candidate, provider)
    if validated is not None:
        return validated
    return str(provider["page_url"])


def _safe_public_url_checked(candidate: Any, provider: dict[str, Any]) -> str | None:
    return _validate_public_url(candidate, provider)


def _incident_status(value: Any) -> str:
    if not isinstance(value, str):
        return "unknown"
    try:
        cleaned = re.sub(
            r"[^a-z0-9_]",
            "",
            value.strip().lower().replace(" ", "_").replace("-", "_"),
        )
    except Exception:
        return "unknown"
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
    *,
    limit: int = MAX_INCIDENTS_PER_PROVIDER,
) -> None:
    if incident is None or len(incidents) >= limit:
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
    for item in items[:MAX_FEED_ITEMS]:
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
            or item.get("updated")
            or item.get("starts_at")
            or item.get("scheduled_for")
        )
        incident = _incident(
            provider,
            title=item.get("title") or item.get("name"),
            url=item.get("url") or item.get("shortlink") or item.get("link"),
            status=raw_status,
            updated_at=updated,
        )
        _append_incident(incidents, seen, incident)
    return incidents


def _collect_scheduled_maintenances(
    provider: dict[str, Any],
    items: Any,
) -> list[dict[str, Any]]:
    scheduled: list[dict[str, Any]] = []
    if not isinstance(items, list):
        return scheduled
    seen: set[tuple[str, str]] = set()
    for item in items[:MAX_FEED_ITEMS]:
        if len(scheduled) >= MAX_SCHEDULED_MAINTENANCES_PER_PROVIDER:
            break
        if not isinstance(item, dict):
            continue
        raw_status = item.get("status")
        normalized_status = _incident_status(raw_status)
        if normalized_status in {
            "resolved",
            "completed",
            "postmortem",
            "cancelled",
        }:
            continue
        updated = (
            item.get("scheduled_for")
            or item.get("starts_at")
            or item.get("updated_at")
            or item.get("created_at")
            or item.get("updated")
        )
        display_status = (
            "scheduled"
            if normalized_status in {"scheduled", "not_started", "upcoming", "planned", "maintenance", "unknown"}
            else normalized_status
        )
        incident = _incident(
            provider,
            title=item.get("title") or item.get("name"),
            url=item.get("url") or item.get("shortlink") or item.get("link"),
            status=display_status,
            updated_at=updated,
        )
        _append_incident(
            scheduled,
            seen,
            incident,
            limit=MAX_SCHEDULED_MAINTENANCES_PER_PROVIDER,
        )
    return scheduled


def _statusio_status(value: Any) -> str | None:
    if isinstance(value, dict):
        status = _normalize_status(value.get("status"))
        if status is not None:
            return status
        code = value.get("status_code")
        try:
            if isinstance(code, bool):
                return None
            if isinstance(code, str):
                code = int(code)
            if isinstance(code, int):
                return _STATUSIO_CODES.get(code)
        except (TypeError, ValueError):
            return None
        return None
    return _normalize_status(value)


def _parse_statuspage(
    payload: dict[str, Any], provider: dict[str, Any]
) -> tuple[str | None, list[dict[str, Any]], list[dict[str, Any]]] | None:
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
        for component in components[:MAX_FEED_ITEMS]:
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
    # Scheduled maintenance is an upcoming window, not an active incident and
    # never overrides the provider's reported current status.
    scheduled = _collect_scheduled_maintenances(provider, payload.get("scheduled_maintenances"))
    return status, incidents, scheduled


def _parse_modal(
    payload: dict[str, Any], provider: dict[str, Any]
) -> tuple[str | None, list[dict[str, Any]], list[dict[str, Any]]] | None:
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
    for item in included[:MAX_FEED_ITEMS]:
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
                updated_at=item_attributes.get("starts_at") or item_attributes.get("updated_at"),
            )
            _append_incident(incidents, seen, incident)

    resources = payload.get("resources")
    if isinstance(resources, list):
        for resource in resources[:MAX_FEED_ITEMS]:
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
    return status, incidents, []


def _parse_statusio(
    payload: dict[str, Any], provider: dict[str, Any]
) -> tuple[str | None, list[dict[str, Any]], list[dict[str, Any]]] | None:
    result = payload.get("result")
    if not isinstance(result, dict):
        return None

    status = _statusio_status(result.get("status_overall"))
    if status is None:
        component_statuses: list[str] = []
        components = result.get("status")
        if isinstance(components, list):
            for component in components[:MAX_FEED_ITEMS]:
                normalized = _statusio_status(component)
                if normalized is not None:
                    component_statuses.append(normalized)
        status = _worst_status(component_statuses)
    if status is None:
        return None

    incidents = _collect_incidents(provider, result.get("incidents"), include_resolved=False)
    scheduled: list[dict[str, Any]] = []
    maintenance = result.get("maintenance")
    if isinstance(maintenance, dict):
        scheduled = _collect_scheduled_maintenances(provider, maintenance.get("upcoming"))
        active_maintenance = _collect_incidents(provider, maintenance.get("active"), include_resolved=False)
        seen = {(incident["title"], incident["url"]) for incident in incidents}
        for item in active_maintenance:
            _append_incident(incidents, seen, item)
    return status, incidents, scheduled


def _parse_generic(
    payload: dict[str, Any], provider: dict[str, Any]
) -> tuple[str | None, list[dict[str, Any]], list[dict[str, Any]]] | None:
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
        else payload.get("aggregate_state") or payload.get("state") or payload.get("level")
    )
    status = _normalize_status(status_value)
    if status is None:
        return None
    incidents = _collect_incidents(provider, payload.get("incidents"), include_resolved=False)
    scheduled = _collect_scheduled_maintenances(provider, payload.get("scheduled_maintenances"))
    return status, incidents, scheduled


def _parse_feed(
    payload: dict[str, Any], provider: dict[str, Any]
) -> tuple[str | None, list[dict[str, Any]], list[dict[str, Any]]] | None:
    adapter = provider.get("adapter")
    if adapter == "statuspage":
        return _parse_statuspage(payload, provider)
    if adapter == "modal":
        return _parse_modal(payload, provider)
    if adapter == "statusio":
        return _parse_statusio(payload, provider)
    return _parse_generic(payload, provider)


def _local_name(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(element: Any, names: set[str]) -> str | None:
    for child in list(element):
        if _local_name(child.tag) in names:
            text = child.text
            if isinstance(text, str):
                return text
    return None


def _parse_rss_feed(
    body: bytes, provider: dict[str, Any]
) -> tuple[str | None, list[dict[str, Any]], list[dict[str, Any]]] | None:
    """Parse bounded RSS/Atom XML with DTD and entity expansion disabled.

    Returns ``(None, incidents, scheduled_maintenances)`` when the XML is valid
    but no current operational status is derivable (e.g. Dodo's incident feed).
    """
    if len(body) > MAX_FEED_BYTES:
        return None
    try:
        root = DefusedElementTree.fromstring(
            body,
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        )
    except (
        DefusedXmlException,
        ParseError,
        LookupError,
        UnicodeError,
        ValueError,
        TypeError,
        RecursionError,
    ):
        return None

    root_name = _local_name(root.tag)
    if root_name not in {"rss", "rdf", "feed"}:
        return None

    items: list[Any] = []
    if root_name == "feed":
        items = [child for child in list(root) if _local_name(child.tag) in {"entry"}]
    else:
        channel = next(
            (child for child in list(root) if _local_name(child.tag) == "channel"),
            None,
        )
        if channel is None:
            return None
        items = [child for child in list(channel) if _local_name(child.tag) == "item"]

    incidents: list[dict[str, Any]] = []
    scheduled: list[dict[str, Any]] = []
    seen_incidents: set[tuple[str, str]] = set()
    seen_scheduled: set[tuple[str, str]] = set()
    now = _utcnow()

    for item in items[:MAX_FEED_ITEMS]:
        title = _clean_text(_child_text(item, {"title"}))
        if not title:
            continue
        link = _child_text(item, {"link"})
        if link is None:
            # Atom links carry their target in the href attribute.
            for child in list(item):
                if _local_name(child.tag) == "link":
                    href = child.attrib.get("href")
                    if isinstance(href, str):
                        link = href
                        break
        guid = _child_text(item, {"guid", "id"})
        link = link or guid
        raw_date = _child_text(item, {"pubdate", "published", "updated", "date"})
        published_at = _safe_rss_timestamp(raw_date)
        raw_status = _child_text(item, {"status", "category", "state"})

        lowered_title = title.lower()
        lowered_link = (link or "").lower()
        is_scheduled = (
            "/scheduled-events/" in lowered_link
            or "/scheduled-maintenance" in lowered_link
            or lowered_title.startswith("scheduled maintenance")
            or lowered_title.startswith("maintenance:")
            or _incident_status(raw_status) in {"scheduled", "maintenance"}
        )

        if is_scheduled:
            if len(scheduled) >= MAX_SCHEDULED_MAINTENANCES_PER_PROVIDER:
                continue
            if published_at is not None:
                try:
                    if datetime.fromisoformat(published_at) < now:
                        # Historical maintenance entries are not upcoming
                        # scheduled windows and must not read as active.
                        continue
                except ValueError:
                    pass
            incident = _incident(
                provider,
                title=title,
                url=link,
                status="scheduled",
                updated_at=published_at,
            )
            _append_incident(
                scheduled,
                seen_scheduled,
                incident,
                limit=MAX_SCHEDULED_MAINTENANCES_PER_PROVIDER,
            )
        else:
            if len(incidents) >= MAX_INCIDENTS_PER_PROVIDER:
                continue
            incident = _incident(
                provider,
                title=title,
                url=link,
                status=raw_status if isinstance(raw_status, str) and raw_status.strip() else "reported",
                updated_at=published_at,
            )
            _append_incident(incidents, seen_incidents, incident)

    return None, incidents, scheduled


def _parse_feed_body(
    body: bytes, provider: dict[str, Any]
) -> tuple[str | None, list[dict[str, Any]], list[dict[str, Any]]] | None:
    if provider.get("adapter") == "rss":
        return _parse_rss_feed(body, provider)
    try:
        text = body.decode("utf-8")
    except (UnicodeDecodeError, UnicodeError):
        return None
    payload = json.loads(text)
    if not isinstance(payload, dict):
        return None
    return _parse_feed(payload, provider)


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


def _unknown_provider(
    provider: dict[str, Any],
    *,
    checked_at: str,
    detail: str,
    incidents: list[dict[str, Any]] | None = None,
    scheduled_maintenances: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "key": provider["key"],
        "name": provider["name"],
        "status": "unknown",
        "last_checked": checked_at,
        "last_success": _last_success.get(provider["key"]),
        "source_url": provider["page_url"],
        "incidents": list(incidents or []),
        "scheduled_maintenances": list(scheduled_maintenances or []),
        "detail": detail,
    }


async def _read_bounded_body(response: Any, *, provider_key: str) -> bytes | None:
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


async def _fetch_body(client: Any, url: str, *, provider_key: str) -> bytes | None:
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
        return _unknown_provider(provider, checked_at=checked_at, detail="feed_unavailable")

    body = await _fetch_body(client, feed_url, provider_key=provider["key"])
    if body is None:
        return _unknown_provider(provider, checked_at=checked_at, detail="unavailable")

    try:
        parsed = _parse_feed_body(body, provider)
        if parsed is None:
            return _unknown_provider(
                provider,
                checked_at=checked_at,
                detail=str(provider.get("malformed_detail") or "unavailable"),
            )

        status, incidents, scheduled = parsed
        if status is None:
            return _unknown_provider(
                provider,
                checked_at=checked_at,
                detail="status_not_reported",
                incidents=incidents,
                scheduled_maintenances=scheduled,
            )
        if status not in ALLOWED_STATUSES or status == "unknown":
            return _unknown_provider(
                provider,
                checked_at=checked_at,
                detail=str(provider.get("malformed_detail") or "unavailable"),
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
            "scheduled_maintenances": scheduled,
        }
    except Exception as exc:
        # Isolate every decode/parse/normalize edge case (deep JSON recursion,
        # lone surrogates, tz overflow, malformed shapes) to this provider.
        logger.warning(
            "Provider status feed parse failed",
            extra={"provider": provider["key"], "error_type": type(exc).__name__},
        )
        return _unknown_provider(
            provider,
            checked_at=checked_at,
            detail=str(provider.get("malformed_detail") or "unavailable"),
        )


async def _check_provider_isolated(
    client: Any,
    provider: dict[str, Any],
    feed_url: str | None,
) -> dict[str, Any]:
    checked_at = _now_iso()
    try:
        return await _check_provider(client, provider, feed_url)
    except Exception as exc:
        logger.warning(
            "Provider status check failed",
            extra={"provider": provider["key"], "error_type": type(exc).__name__},
        )
        return _unknown_provider(provider, checked_at=checked_at, detail="unavailable")


async def _build_snapshot() -> dict[str, Any]:
    resolved: list[tuple[dict[str, Any], str | None]] = []
    for provider in PROVIDERS:
        try:
            feed_url = _resolve_feed_url(provider)
        except Exception:
            feed_url = None
        resolved.append((provider, feed_url))
    if any(feed_url for _, feed_url in resolved):
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(FEED_TIMEOUT_SECONDS),
            follow_redirects=False,
            headers=dict(PUBLIC_FEED_HEADERS),
        )
        async with client:
            providers = await asyncio.gather(
                *(_check_provider_isolated(client, provider, feed_url) for provider, feed_url in resolved)
            )
    else:
        providers = [
            _unknown_provider(provider, checked_at=_now_iso(), detail="feed_unavailable") for provider, _ in resolved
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


def _merge_last_success(payload: Any) -> None:
    if not isinstance(payload, dict):
        return
    valid_keys = {provider["key"] for provider in PROVIDERS}
    for key, value in payload.items():
        if not isinstance(key, str) or key not in valid_keys:
            continue
        if not isinstance(value, str):
            continue
        canonical = _safe_timestamp(value)
        if canonical is None:
            continue
        existing = _last_success.get(key)
        if existing is None or canonical > existing:
            _last_success[key] = canonical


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
    # Opportunistically restore last-success markers from an existing snapshot.
    last_success_source: dict[str, str] = {}
    for provider in payload["providers"]:
        if isinstance(provider, dict):
            key = provider.get("key")
            value = provider.get("last_success")
            if isinstance(key, str) and isinstance(value, str):
                last_success_source[key] = value
    _merge_last_success(last_success_source)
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


async def _load_redis_last_success() -> None:
    client = _active_redis_cache_client()
    if client is None:
        return
    try:
        raw = await asyncio.wait_for(client.get(REDIS_LAST_SUCCESS_KEY), timeout=0.5)
    except Exception:
        return
    if not raw:
        return
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return
    _merge_last_success(payload)


async def _write_redis_last_success() -> None:
    client = _active_redis_cache_client()
    if client is None or not _last_success:
        return
    try:
        await asyncio.wait_for(
            client.set(
                REDIS_LAST_SUCCESS_KEY,
                json.dumps(_last_success, separators=(",", ":"), sort_keys=True),
                ex=LAST_SUCCESS_TTL_SECONDS,
            ),
            timeout=0.5,
        )
    except Exception:
        return


def _fresh_cached_snapshot(now: float) -> dict[str, Any] | None:
    if _cache is not None and now - _cache[0] < CACHE_TTL_SECONDS:
        return {**_cache[1], "cached": True}
    return None


def _stale_cached_snapshot(now: float) -> dict[str, Any] | None:
    if _cache is not None and now - _cache[0] < STALE_TTL_SECONDS:
        return {**_cache[1], "cached": True}
    return None


def _snapshot_age_seconds(snapshot: dict[str, Any]) -> float | None:
    canonical = _safe_timestamp(snapshot.get("generated_at"))
    if canonical is None:
        return None
    try:
        generated = datetime.fromisoformat(canonical)
        return (_utcnow() - generated).total_seconds()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


async def _fresh_redis_cached_snapshot() -> dict[str, Any] | None:
    global _cache
    snapshot = await _read_redis_snapshot()
    if snapshot is None:
        return None
    age = _snapshot_age_seconds(snapshot)
    if age is None or age < 0 or age >= CACHE_TTL_SECONDS:
        return None
    _cache = (_monotonic() - age, snapshot)
    return {**snapshot, "cached": True}


async def _build_and_store_snapshot() -> dict[str, Any]:
    global _cache
    await _load_redis_last_success()
    snapshot = await _build_snapshot()
    _cache = (_monotonic(), snapshot)
    await _write_redis_snapshot(snapshot)
    await _write_redis_last_success()
    return snapshot


async def _run_background_refresh() -> None:
    async with asyncio.timeout(REFRESH_TIMEOUT_SECONDS):
        async with _refresh_lock:
            if _fresh_cached_snapshot(_monotonic()) is not None:
                return
            if await _fresh_redis_cached_snapshot() is not None:
                return
            await _build_and_store_snapshot()


def _background_refresh_done(task: asyncio.Task[None]) -> None:
    global _refresh_task
    if _refresh_task is task:
        _refresh_task = None
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        logger.warning(
            "Provider status background refresh failed",
            extra={"error_type": type(exc).__name__},
        )


def _start_background_refresh() -> None:
    global _refresh_task
    if _refresh_task is not None and not _refresh_task.done():
        return
    task = asyncio.create_task(
        _run_background_refresh(),
        name="provider-status-refresh",
        context=contextvars.Context(),
    )
    _refresh_task = task
    task.add_done_callback(_background_refresh_done)


async def shutdown_provider_status_refresh() -> None:
    global _refresh_task
    task = _refresh_task
    _refresh_task = None
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        logger.warning(
            "Provider status background refresh failed during shutdown",
            extra={"error_type": type(exc).__name__},
        )


async def get_provider_statuses() -> dict[str, Any]:
    """Return the cached read-only provider status snapshot."""
    cached = _fresh_cached_snapshot(_monotonic())
    if cached is not None:
        return cached

    stale = _stale_cached_snapshot(_monotonic())
    if stale is not None:
        _start_background_refresh()
        return stale

    redis_snapshot = await _fresh_redis_cached_snapshot()
    if redis_snapshot is not None:
        return redis_snapshot

    async with _refresh_lock:
        cached = _fresh_cached_snapshot(_monotonic())
        if cached is not None:
            return cached
        redis_snapshot = await _fresh_redis_cached_snapshot()
        if redis_snapshot is not None:
            return redis_snapshot
        return await _build_and_store_snapshot()
