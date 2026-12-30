"""Server-side read-only Google Search Console SEO/content analytics (#2068).

The browser never supplies credentials, a property, or a Google URL. This
module mints a short-lived service-account JWT, exchanges it at Google's OAuth
token endpoint with the read-only ``webmasters.readonly`` scope, verifies the
configured property in the sites list, and queries finalized web search
analytics for a fixed 7/30/90-day range ending yesterday in Pacific Time.

Security and privacy boundary
-----------------------------
* Credentials come only from server-side settings. Access tokens and private
  keys are never logged, returned, cached in Redis, or included in errors.
* Upstream error bodies are never echoed or logged. Errors use fixed sanitized
  codes: ``permission_denied``, ``rate_limited``, ``upstream_unavailable`` and
  ``timeout``.
* Upstream rows are projected onto explicit numeric/text fields with bounded
  row counts, date ranges and numeric ranges; non-finite values are rejected.
* Access tokens are cached briefly in process memory. Successful reports are
  cached best-effort in Redis for 15 minutes under a property-hash + range key;
  a Redis outage degrades to a live request without failing the endpoint.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import jwt

from ..core import redis as redis_core
from ..core.config import (
    GOOGLE_SEARCH_CONSOLE_TOKEN_URI,
    parse_google_search_console_service_account,
    settings,
)
from ..core.logging import get_logger

logger = get_logger(__name__)

ALLOWED_DAYS: tuple[int, ...] = (7, 30, 90)
DEFAULT_DAYS = 30
PACIFIC_TIMEZONE = "America/Los_Angeles"
WEBMASTERS_READONLY_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"
SITES_URL = "https://www.googleapis.com/webmasters/v3/sites"
SEARCH_ANALYTICS_URL = (
    "https://www.googleapis.com/webmasters/v3/sites/{site_url}/searchAnalytics/query"
)

TOP_ROWS = 20
TOP_ROWS_FETCH_LIMIT = TOP_ROWS + 1
MAX_UPSTREAM_ROWS = 500
MAX_TREND_ROWS = 90
MAX_METRIC_VALUE = 1_000_000_000.0
MAX_POSITION = 1000.0
MAX_QUERY_LENGTH = 500
MAX_PAGE_LENGTH = 2048
MAX_RESPONSE_BYTES = 512 * 1024
MAX_TOKEN_LENGTH = 8192
TOKEN_LIFETIME_SECONDS = 3600
TOKEN_REFRESH_MARGIN_SECONDS = 60
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_CACHE_SECONDS = 900
CACHE_TIMEOUT_SECONDS = 0.5
REDIS_CACHE_PREFIX = "latexy:admin:search_console:v1"

LIMITATIONS: tuple[str, ...] = (
    "Search Console does not provide dwell time.",
    (
        "Search Console data is finalized web search data ending yesterday in "
        "Pacific Time; today's partial data is excluded."
    ),
    (
        "Search Console may omit anonymized or low-volume queries, so totals can "
        "differ from first-party analytics."
    ),
)

try:  # pragma: no cover - zoneinfo is present in production images
    _PACIFIC_TZ: timezone | ZoneInfo = ZoneInfo(PACIFIC_TIMEZONE)
except ZoneInfoNotFoundError:  # pragma: no cover - minimal Windows fallback
    _PACIFIC_TZ = timezone(timedelta(hours=-8))


class SearchConsoleError(Exception):
    """Base error with a fixed safe code and generic message."""

    code = "upstream_unavailable"
    status_code = 502
    default_message = "Google Search Console request failed."

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.default_message)
        self.message = str(self) if message else self.default_message


class SearchConsoleValidationError(SearchConsoleError):
    code = "invalid_request"
    status_code = 422
    default_message = "Invalid Search Console request."


class SearchConsoleNotConfigured(SearchConsoleError):
    code = "not_configured"
    status_code = 503
    default_message = "Google Search Console analytics are not configured on this server."


class SearchConsoleInvalidConfiguration(SearchConsoleError):
    code = "invalid_configuration"
    status_code = 503
    default_message = "Google Search Console configuration is invalid on this server."


class SearchConsolePermissionDenied(SearchConsoleError):
    code = "permission_denied"
    status_code = 403
    default_message = "Google Search Console access was denied for the configured property."


class SearchConsoleRateLimited(SearchConsoleError):
    code = "rate_limited"
    status_code = 429
    default_message = "Google Search Console rate limit exceeded; retry later."


class SearchConsoleUpstreamUnavailable(SearchConsoleError):
    code = "upstream_unavailable"
    status_code = 502
    default_message = "Google Search Console is temporarily unavailable."


class SearchConsoleTimeout(SearchConsoleError):
    code = "timeout"
    status_code = 504
    default_message = "Google Search Console request timed out."


# Backwards-friendly alias for callers that prefer the shorter name.
SearchConsoleUpstreamError = SearchConsoleUpstreamUnavailable


@dataclass(frozen=True)
class SearchConsoleWindow:
    days: int
    start_date: str
    end_date: str
    timezone: str = PACIFIC_TIMEZONE


_token_lock = threading.Lock()
_token_cache: dict[str, tuple[str, float]] = {}


def reset_search_console_state() -> None:
    """Test/operator seam: discard cached access tokens."""
    with _token_lock:
        _token_cache.clear()


reset_search_console_caches = reset_search_console_state


def pacific_today(now: datetime | None = None) -> date:
    """Return the current calendar date in Search Console's Pacific Time."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(_PACIFIC_TZ).date()


def date_window(days: int, *, today: date | None = None) -> SearchConsoleWindow:
    """Return an inclusive finalized window ending yesterday in Pacific Time."""
    if isinstance(days, bool) or days not in ALLOWED_DAYS:
        raise SearchConsoleValidationError("days must be one of 7, 30, or 90.")
    end_date = (today or pacific_today()) - timedelta(days=1)
    start_date = end_date - timedelta(days=days - 1)
    return SearchConsoleWindow(
        days=days,
        start_date=start_date.isoformat(),
        end_date=end_date.isoformat(),
    )


def google_search_console_status() -> dict[str, Any]:
    """Return safe configuration status without exposing credentials."""
    return settings.google_search_console_configuration()


def _load_configuration() -> tuple[str, dict[str, Any]]:
    state = google_search_console_status()
    if state["status"] == "disabled":
        raise SearchConsoleNotConfigured()
    if state["status"] != "configured" or not state.get("property"):
        raise SearchConsoleInvalidConfiguration()
    raw_credentials = getattr(
        settings, "GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_JSON_B64", ""
    )
    try:
        account = parse_google_search_console_service_account(raw_credentials)
    except ValueError:
        raise SearchConsoleInvalidConfiguration() from None
    return str(state["property"]), account


def _setting_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = getattr(settings, name, default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def _timeout_seconds() -> float:
    raw = getattr(settings, "GOOGLE_SEARCH_CONSOLE_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_SECONDS
    if not math.isfinite(value):
        return DEFAULT_TIMEOUT_SECONDS
    return max(0.5, min(30.0, value))


def _cache_seconds() -> int:
    return _setting_int(
        "GOOGLE_SEARCH_CONSOLE_CACHE_SECONDS",
        DEFAULT_CACHE_SECONDS,
        minimum=60,
        maximum=3600,
    )


def _active_redis_cache_client() -> Any | None:
    client = getattr(redis_core, "redis_cache_client", None)
    if client is not None:
        return client
    manager = getattr(redis_core, "redis_manager", None)
    return getattr(manager, "redis_cache_client", None) if manager is not None else None


def report_cache_key(property_value: str, days: int) -> str:
    """Build a cache key from a property hash and day range only."""
    digest = hashlib.sha256(property_value.strip().encode("utf-8")).hexdigest()
    return f"{REDIS_CACHE_PREFIX}:{digest}:{int(days)}"


async def _read_report_cache(key: str) -> dict[str, Any] | None:
    client = _active_redis_cache_client()
    if client is None:
        return None
    try:
        raw = await asyncio.wait_for(client.get(key), timeout=CACHE_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.warning("Search Console report cache read unavailable (%s)", type(exc).__name__)
        return None
    if not raw:
        return None
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        payload = json.loads(raw)
    except (TypeError, ValueError, UnicodeDecodeError):
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("status") != "ready"
        or not isinstance(payload.get("property"), str)
        or not isinstance(payload.get("period"), dict)
        or not isinstance(payload.get("summary"), dict)
        or not isinstance(payload.get("trend"), list)
    ):
        return None
    return {**payload, "cached": True}


async def _write_report_cache(key: str, report: Mapping[str, Any]) -> None:
    client = _active_redis_cache_client()
    if client is None:
        return
    try:
        payload = json.dumps({**report, "cached": False}, separators=(",", ":"))
        if len(payload.encode("utf-8")) > MAX_RESPONSE_BYTES:
            return
        await asyncio.wait_for(
            client.set(key, payload, ex=_cache_seconds()),
            timeout=CACHE_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.warning("Search Console report cache write unavailable (%s)", type(exc).__name__)


def _token_cache_key(account: Mapping[str, Any]) -> str:
    material = "\0".join(
        (
            str(account.get("client_email") or ""),
            str(account.get("private_key_id") or ""),
            str(account.get("token_uri") or ""),
        )
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _cached_access_token(key: str) -> str | None:
    now = time.monotonic()
    with _token_lock:
        entry = _token_cache.get(key)
        if entry is None:
            return None
        token, expires_at = entry
        if expires_at <= now:
            _token_cache.pop(key, None)
            return None
        return token


def _store_access_token(key: str, token: str, expires_in: float) -> None:
    lifetime = min(float(expires_in), float(TOKEN_LIFETIME_SECONDS))
    cache_for = lifetime - TOKEN_REFRESH_MARGIN_SECONDS
    if cache_for <= 0:
        return
    with _token_lock:
        _token_cache[key] = (token, time.monotonic() + cache_for)


def _mint_service_account_assertion(
    account: Mapping[str, Any], *, now: int | None = None
) -> str:
    issued_at = int(time.time()) if now is None else int(now)
    claims = {
        "iss": account["client_email"],
        "scope": WEBMASTERS_READONLY_SCOPE,
        "aud": account["token_uri"],
        "iat": issued_at,
        "exp": issued_at + TOKEN_LIFETIME_SECONDS,
    }
    headers = (
        {"kid": account["private_key_id"]}
        if account.get("private_key_id")
        else None
    )
    try:
        assertion = jwt.encode(
            claims,
            account["private_key"],
            algorithm="RS256",
            headers=headers,
        )
    except Exception:
        # Never surface key parsing details or credential material.
        raise SearchConsoleInvalidConfiguration() from None
    if isinstance(assertion, bytes):  # pragma: no cover - PyJWT 2 returns str
        assertion = assertion.decode("utf-8")
    return assertion


async def _request_json(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    timeout: float,
    error_scope: str,
    params: Mapping[str, Any] | None = None,
    data: Mapping[str, Any] | None = None,
    json_body: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Perform one bounded upstream JSON request with sanitized errors."""
    request_headers = {
        "Accept": "application/json",
        **dict(headers),
    }

    async def _fetch() -> bytes:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
        ) as client:
            async with client.stream(
                method.upper(),
                url,
                headers=request_headers,
                params=dict(params) if params else None,
                data=dict(data) if data else None,
                json=dict(json_body) if json_body is not None else None,
            ) as response:
                status_code = response.status_code
                if status_code == 429:
                    raise SearchConsoleRateLimited()
                if status_code >= 300 or status_code < 200:
                    if error_scope == "token" and status_code in {400, 401, 403}:
                        raise SearchConsolePermissionDenied()
                    if status_code in {401, 403}:
                        raise SearchConsolePermissionDenied()
                    raise SearchConsoleUpstreamUnavailable()

                content_length = None
                if response.headers:
                    content_length = response.headers.get("content-length")
                if content_length is not None:
                    try:
                        if int(content_length) > MAX_RESPONSE_BYTES:
                            raise SearchConsoleUpstreamUnavailable()
                    except ValueError:
                        pass
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if not chunk:
                        continue
                    if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise SearchConsoleUpstreamUnavailable()
                    body.extend(chunk)
                return bytes(body)

    try:
        raw_body = await asyncio.wait_for(_fetch(), timeout=timeout)
    except SearchConsoleError:
        raise
    except (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException) as exc:
        logger.warning("Search Console request timed out (%s)", type(exc).__name__)
        raise SearchConsoleTimeout() from None
    except httpx.HTTPError as exc:
        logger.warning("Search Console transport error (%s)", type(exc).__name__)
        raise SearchConsoleUpstreamUnavailable() from None
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.warning("Search Console request failed (%s)", type(exc).__name__)
        raise SearchConsoleUpstreamUnavailable() from None

    if not raw_body:
        raise SearchConsoleUpstreamUnavailable()
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise SearchConsoleUpstreamUnavailable() from None
    if not isinstance(payload, dict):
        raise SearchConsoleUpstreamUnavailable()
    return payload


async def _fetch_access_token(account: Mapping[str, Any], *, timeout: float) -> str:
    cache_key = _token_cache_key(account)
    cached = _cached_access_token(cache_key)
    if cached is not None:
        return cached

    assertion = _mint_service_account_assertion(account)
    payload = await _request_json(
        "POST",
        GOOGLE_SEARCH_CONSOLE_TOKEN_URI,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": assertion,
        },
        timeout=timeout,
        error_scope="token",
    )
    access_token = payload.get("access_token")
    if (
        not isinstance(access_token, str)
        or not access_token.strip()
        or len(access_token) > MAX_TOKEN_LENGTH
        or any(
            character.isspace() or ord(character) < 32 or ord(character) == 127
            for character in access_token
        )
    ):
        raise SearchConsoleUpstreamUnavailable()
    token_type = payload.get("token_type")
    if token_type is not None and (
        not isinstance(token_type, str) or token_type.strip().lower() != "bearer"
    ):
        raise SearchConsoleUpstreamUnavailable()
    expires_in_raw = payload.get("expires_in")
    if (
        isinstance(expires_in_raw, bool)
        or not isinstance(expires_in_raw, (int, float))
        or not math.isfinite(float(expires_in_raw))
        or float(expires_in_raw) <= 0
    ):
        raise SearchConsoleUpstreamUnavailable()
    token = access_token.strip()
    _store_access_token(cache_key, token, float(expires_in_raw))
    return token


async def _verify_configured_property(
    access_token: str, property_value: str, *, timeout: float
) -> None:
    payload = await _request_json(
        "GET",
        SITES_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=timeout,
        error_scope="sites",
    )
    entries = payload.get("siteEntry")
    if entries is None:
        raise SearchConsolePermissionDenied()
    if not isinstance(entries, list) or len(entries) > 5000:
        raise SearchConsoleUpstreamUnavailable()
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        site_url = entry.get("siteUrl")
        if not isinstance(site_url, str) or site_url.strip() != property_value:
            continue
        permission_level = entry.get("permissionLevel")
        if permission_level is None:
            return
        if isinstance(permission_level, str) and permission_level in {
            "siteOwner",
            "siteFullUser",
            "siteRestrictedUser",
        }:
            return
        raise SearchConsolePermissionDenied()
    raise SearchConsolePermissionDenied()


async def _query_search_analytics(
    access_token: str,
    property_value: str,
    *,
    dimension: str,
    window: SearchConsoleWindow,
    row_limit: int,
    timeout: float,
) -> list[Any]:
    encoded_property = quote(property_value, safe="")
    url = SEARCH_ANALYTICS_URL.format(site_url=encoded_property)
    payload = await _request_json(
        "POST",
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json_body={
            "startDate": window.start_date,
            "endDate": window.end_date,
            "dimensions": [dimension],
            "type": "web",
            "dataState": "final",
            "rowLimit": row_limit,
            "startRow": 0,
        },
        timeout=timeout,
        error_scope="query",
    )
    rows = payload.get("rows")
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise SearchConsoleUpstreamUnavailable()
    if len(rows) > MAX_UPSTREAM_ROWS:
        raise SearchConsoleUpstreamUnavailable()
    return rows


def _bounded_number(
    value: Any, *, minimum: float, maximum: float
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SearchConsoleUpstreamUnavailable()
    number = float(value)
    if not math.isfinite(number) or number < minimum or number > maximum:
        raise SearchConsoleUpstreamUnavailable()
    return number


def _clean_query_key(value: Any) -> str:
    if not isinstance(value, str):
        raise SearchConsoleUpstreamUnavailable()
    cleaned = "".join(
        " " if (ord(character) < 32 or ord(character) == 127) else character
        for character in value
    )
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        raise SearchConsoleUpstreamUnavailable()
    return cleaned[:MAX_QUERY_LENGTH]


def _clean_page_key(value: Any) -> str:
    if not isinstance(value, str):
        raise SearchConsoleUpstreamUnavailable()
    cleaned = "".join(
        character
        for character in value
        if ord(character) >= 32 and ord(character) != 127
    ).strip()
    if not cleaned:
        raise SearchConsoleUpstreamUnavailable()
    return cleaned[:MAX_PAGE_LENGTH]


def _parse_metric_row(
    raw_row: Any,
    *,
    key_kind: str,
    window: SearchConsoleWindow | None = None,
) -> dict[str, Any]:
    if not isinstance(raw_row, Mapping):
        raise SearchConsoleUpstreamUnavailable()
    keys = raw_row.get("keys")
    if not isinstance(keys, list) or len(keys) != 1 or not isinstance(keys[0], str):
        raise SearchConsoleUpstreamUnavailable()

    raw_key = keys[0]
    if key_kind == "date":
        candidate = raw_key.strip()
        if len(candidate) != 10:
            raise SearchConsoleUpstreamUnavailable()
        try:
            parsed_date = date.fromisoformat(candidate)
        except ValueError:
            raise SearchConsoleUpstreamUnavailable() from None
        if parsed_date.isoformat() != candidate:
            raise SearchConsoleUpstreamUnavailable()
        if window is not None and not (
            window.start_date <= candidate <= window.end_date
        ):
            raise SearchConsoleUpstreamUnavailable()
        label = candidate
    elif key_kind == "query":
        label = _clean_query_key(raw_key)
    elif key_kind == "page":
        label = _clean_page_key(raw_key)
    else:  # pragma: no cover - internal call sites are fixed
        raise SearchConsoleUpstreamUnavailable()

    clicks_raw = _bounded_number(
        raw_row.get("clicks"), minimum=0.0, maximum=MAX_METRIC_VALUE
    )
    impressions_raw = _bounded_number(
        raw_row.get("impressions"), minimum=0.0, maximum=MAX_METRIC_VALUE
    )
    if "ctr" in raw_row and raw_row.get("ctr") is not None:
        _bounded_number(raw_row.get("ctr"), minimum=0.0, maximum=1.0)
    position: float | None = None
    if "position" in raw_row and raw_row.get("position") is not None:
        position = _bounded_number(
            raw_row.get("position"), minimum=0.0, maximum=MAX_POSITION
        )
    if impressions_raw > 0 and position is None:
        raise SearchConsoleUpstreamUnavailable()

    clicks = int(round(clicks_raw))
    impressions = int(round(impressions_raw))
    ctr = (clicks / impressions) if impressions > 0 else 0.0
    average_position = (
        round(position, 4)
        if impressions > 0 and position is not None
        else None
    )
    return {
        "label": label,
        "clicks": clicks,
        "impressions": impressions,
        "ctr": round(ctr, 6),
        "average_position": average_position,
    }


def _parse_trend_rows(
    rows: list[Any], window: SearchConsoleWindow
) -> list[dict[str, Any]]:
    if len(rows) > max(MAX_TREND_ROWS, window.days):
        raise SearchConsoleUpstreamUnavailable()
    by_date: dict[str, dict[str, Any]] = {}
    for raw_row in rows:
        parsed = _parse_metric_row(raw_row, key_kind="date", window=window)
        label = parsed.pop("label")
        if label in by_date:
            raise SearchConsoleUpstreamUnavailable()
        by_date[label] = parsed

    start = date.fromisoformat(window.start_date)
    trend: list[dict[str, Any]] = []
    for offset in range(window.days):
        day = (start + timedelta(days=offset)).isoformat()
        row = by_date.get(day)
        if row is None:
            trend.append(
                {
                    "date": day,
                    "clicks": 0,
                    "impressions": 0,
                    "ctr": 0.0,
                    "average_position": None,
                }
            )
        else:
            trend.append({"date": day, **row})
    return trend


def _parse_breakdown_rows(
    rows: list[Any], *, key_kind: str
) -> tuple[list[dict[str, Any]], bool]:
    parsed = [
        _parse_metric_row(raw_row, key_kind=key_kind)
        for raw_row in rows
    ]
    parsed.sort(
        key=lambda item: (
            -int(item["clicks"]),
            -int(item["impressions"]),
            str(item["label"]).lower(),
        )
    )
    truncated = len(parsed) > TOP_ROWS
    visible = parsed[:TOP_ROWS]
    field_name = "query" if key_kind == "query" else "page"
    shaped = [
        {
            field_name: item["label"],
            "clicks": item["clicks"],
            "impressions": item["impressions"],
            "ctr": item["ctr"],
            "average_position": item["average_position"],
        }
        for item in visible
    ]
    return shaped, truncated


def _summarize(trend: list[dict[str, Any]]) -> dict[str, Any]:
    clicks = sum(int(row["clicks"]) for row in trend)
    impressions = sum(int(row["impressions"]) for row in trend)
    weighted_position = 0.0
    weighted_impressions = 0
    for row in trend:
        position = row.get("average_position")
        row_impressions = int(row["impressions"])
        if (
            position is not None
            and row_impressions > 0
            and isinstance(position, (int, float))
            and math.isfinite(float(position))
        ):
            weighted_position += float(position) * row_impressions
            weighted_impressions += row_impressions
    ctr = (clicks / impressions) if impressions > 0 else 0.0
    average_position = (
        round(weighted_position / weighted_impressions, 4)
        if impressions > 0 and weighted_impressions > 0
        else None
    )
    return {
        "clicks": clicks,
        "impressions": impressions,
        "ctr": round(ctr, 6),
        "average_position": average_position,
    }


def build_report(
    *,
    property_value: str,
    window: SearchConsoleWindow,
    trend_rows: list[Any],
    query_rows: list[Any],
    page_rows: list[Any],
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Shape validated upstream rows into the public aggregate report."""
    trend = _parse_trend_rows(trend_rows, window)
    top_queries, queries_truncated = _parse_breakdown_rows(
        query_rows, key_kind="query"
    )
    top_pages, pages_truncated = _parse_breakdown_rows(
        page_rows, key_kind="page"
    )
    summary = _summarize(trend)
    generated = generated_at or datetime.now(timezone.utc).isoformat()
    return {
        "status": "ready",
        "configured": True,
        "property": property_value,
        "period": {
            "days": window.days,
            "start_date": window.start_date,
            "end_date": window.end_date,
            "timezone": window.timezone,
            "data_state": "final",
            "search_type": "web",
        },
        "data_through": window.end_date,
        "cached": False,
        "generated_at": generated,
        "summary": summary,
        "trend": trend,
        "top_queries": top_queries,
        "top_pages": top_pages,
        "truncated": {
            "top_queries": queries_truncated,
            "top_pages": pages_truncated,
        },
        "limits": {
            "top_queries": TOP_ROWS,
            "top_pages": TOP_ROWS,
            "trend_days": MAX_TREND_ROWS,
        },
        "limitations": list(LIMITATIONS),
    }


def not_configured_report(days: int = DEFAULT_DAYS) -> dict[str, Any]:
    """Return the explicit 200 not_configured payload without outbound I/O."""
    safe_days = days if days in ALLOWED_DAYS else DEFAULT_DAYS
    return {
        "status": "not_configured",
        "configured": False,
        "reason": "disabled",
        "property": None,
        "days": safe_days,
        "message": SearchConsoleNotConfigured.default_message,
        "limitations": list(LIMITATIONS),
    }


async def get_search_console_report(
    days: int = DEFAULT_DAYS,
) -> dict[str, Any]:
    """Fetch and cache the read-only Search Console report for the range."""
    window = date_window(days)
    property_value, account = _load_configuration()

    cache_key = report_cache_key(property_value, window.days)
    cached = await _read_report_cache(cache_key)
    if cached is not None:
        return cached

    timeout = _timeout_seconds()
    access_token = await _fetch_access_token(account, timeout=timeout)
    await _verify_configured_property(
        access_token, property_value, timeout=timeout
    )
    trend_rows = await _query_search_analytics(
        access_token,
        property_value,
        dimension="date",
        window=window,
        row_limit=window.days,
        timeout=timeout,
    )
    query_rows = await _query_search_analytics(
        access_token,
        property_value,
        dimension="query",
        window=window,
        row_limit=TOP_ROWS_FETCH_LIMIT,
        timeout=timeout,
    )
    page_rows = await _query_search_analytics(
        access_token,
        property_value,
        dimension="page",
        window=window,
        row_limit=TOP_ROWS_FETCH_LIMIT,
        timeout=timeout,
    )
    report = build_report(
        property_value=property_value,
        window=window,
        trend_rows=trend_rows,
        query_rows=query_rows,
        page_rows=page_rows,
    )
    await _write_report_cache(cache_key, report)
    return report
