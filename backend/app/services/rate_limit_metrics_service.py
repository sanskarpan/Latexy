"""Privacy-safe rate-limit operations metrics and advisory review log.

The middleware writes only bounded, hashed aggregates to Redis:

* counters keyed by UTC minute and hour windows and an allowlisted
  route/bucket label (never raw paths or query strings);
* sorted sets of truncated, keyed HMAC-SHA256 client hashes, bounded per window;
* a bounded list of server-validated canonical UUID request ids for recent 429
  responses (never arbitrary client-controlled header values);
* short TTLs so minute windows expire quickly and hour windows stay bounded.

Metric writes are batched and flushed off the request path by a single bounded
in-process worker. The worker uses a short ``asyncio.wait_for`` budget and
``transaction=False`` pipelines; a slow or unavailable Redis never delays the
response path. Limiter fail-open events set local degraded state and queue a
shared degraded marker for that background worker instead of writing Redis on
the request path. Failed metric writes leave shared gap markers so the dashboard
reports explicit ``unavailable`` or ``partial`` windows instead of silently
zero-filling them.

The dashboard is read-only. Review decisions are advisory only. They are
written to ``admin_audit_log`` and never mutate rate-limit counters, allowlists
or limiter configuration. Raw IP addresses, bearer tokens, session tokens,
user agents and unkeyed (reversible) client hashes are never stored or
returned by this module.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import os
import re
import time
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Literal, Mapping
from urllib.parse import quote, urlsplit

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.logging import get_logger
from ..core.redis import redis_manager
from ..core.request_ids import canonical_uuid
from ..database import models
from .admin_audit_service import AdminActor, record_admin_audit

logger = get_logger(__name__)

WindowName = Literal["minute", "hour"]
Outcome = Literal["allowed", "blocked"]
Decision = Literal["false_positive", "expected"]

WINDOW_SECONDS: dict[str, int] = {"minute": 60, "hour": 3600}
WINDOW_TTL_SECONDS: dict[str, int] = {"minute": 120, "hour": 7200}

KEY_PREFIX = "rate_limit_metrics:v1"
DEGRADED_KEY = f"{KEY_PREFIX}:degraded"
GAP_KEY_PREFIX = f"{KEY_PREFIX}:gap"
DEGRADED_TTL_SECONDS = 60
MAX_TRACKED_CLIENTS = 500
# Client tracking is deliberately over-provisioned to 2x the soft cap and only
# trimmed back down past that ceiling. This keeps late heavy hitters from being
# evicted immediately on their first event (the old per-event trim dropped every
# newcomer whenever the set was full, making top offenders trivially evadable).
CLIENT_TRACKING_HARD_CAP = MAX_TRACKED_CLIENTS * 2
MAX_TOP_CLIENTS = 10
MAX_RECENT_429 = 50
MIN_COHORT_SIZE = 5
CLIENT_HASH_LENGTH = 12
MAX_REVIEW_REASON = 500
MAX_REVIEW_PAGE = 100
DEFAULT_REVIEW_PAGE = 50
DEGRADED_WINDOW_SECONDS = 60.0
DEGRADED_WARN_INTERVAL = 60.0
WRITE_FAILURE_WARN_INTERVAL = 60.0

REVIEW_ACTION = "rate_limit.review"
REVIEW_TARGET_TYPE = "rate_limit_client"
REVIEW_DECISIONS: frozenset[str] = frozenset({"false_positive", "expected"})

CLIENT_HASH_PATTERN = re.compile(r"^[0-9a-f]{12}$")
_REQUEST_ID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_SAFE_REASON_MIN = 3
_SAFE_MARKER_REASON = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_EMAIL_RE = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6_CANDIDATE_RE = re.compile(r"(?i)(?:[0-9a-f]{1,4}:){2,}[0-9a-f:]{0,}")

# The same configured BYOK operation limits enforced by
# APIKeyRateLimitMiddleware. Values are calls per rolling window in seconds.
BYOK_LIMITS: dict[str, dict[str, int]] = {
    "validate": {"calls": 10, "window": 300},
    "add_key": {"calls": 5, "window": 3600},
    "delete_key": {"calls": 10, "window": 3600},
}
BYOK_OPERATION_ORDER: tuple[str, ...] = ("validate", "add_key", "delete_key")

# Bounded route/bucket labels. Anything outside this allowlist collapses to
# default:other (or byok:other), so unbounded paths and query strings can never
# become metric labels.
ROUTE_BUCKET_CHOICES: tuple[str, ...] = (
    "default:compile",
    "default:optimize",
    "default:ai",
    "default:ats",
    "default:resumes",
    "default:jobs",
    "default:templates",
    "default:exports",
    "default:admin",
    "default:byok",
    "default:other",
    "lightweight:bootstrap",
    "integration:connect",
    "byok:validate",
    "byok:add_key",
    "byok:delete_key",
    "byok:other",
)
ALLOWED_ROUTE_BUCKETS: frozenset[str] = frozenset(ROUTE_BUCKET_CHOICES)
BYOK_ROUTE_BUCKETS: frozenset[str] = frozenset(
    {"byok:validate", "byok:add_key", "byok:delete_key"}
)

_LIGHTWEIGHT_ROUTE_PATHS = frozenset(
    {
        "/me",
        "/config/entitlements",
        "/config/feature-flags",
        "/tenants/current-context",
        "/telemetry/frontend",
    }
)
_INTEGRATION_ROUTE_PATHS = frozenset(
    {
        "/github/connect",
        "/zotero/connect",
        "/mendeley/connect",
        "/dropbox/connect",
        "/google-drive/connect",
        "/identity/digilocker/connect",
    }
)
_DEFAULT_ROUTE_PREFIXES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("/compile", "/public/compile"), "default:compile"),
    (("/optimize",), "default:optimize"),
    (("/ai", "/llm"), "default:ai"),
    (("/ats",), "default:ats"),
    (("/resumes",), "default:resumes"),
    (("/jobs",), "default:jobs"),
    (("/templates",), "default:templates"),
    (("/export", "/download"), "default:exports"),
    (("/admin",), "default:admin"),
    (("/byok",), "default:byok"),
)

# Limiter fail-open local degraded marker.
_degraded_at: float | None = None
_degraded_reason: str | None = None
_last_degraded_log: float = 0.0

# Metric-write failure log throttle (does NOT flip the whole dashboard to
# unavailable; failed writes are represented per-window via gap markers).
_last_write_failure_log: float = 0.0

# Bounded in-process batch buffers. All are keyed/coalesced so repeated events
# do not grow memory linearly with request count.
_counts_buffer: dict[tuple[int, int, str, str, str], int] = {}
_clients_buffer: dict[tuple[int, int, str, str], int] = {}
_recent_buffer: dict[tuple[int, int], list[str]] = {}
_pending_gap_buckets: dict[tuple[str, int], str] = {}
_pending_degraded_reason: str | None = None
_pending_degraded_at: float | None = None
_flushing = False
_worker_task: asyncio.Task[None] | None = None
_worker_loop: Any = None
# Set only when a degraded marker is queued while an existing worker is
# active. A failed flush consumes this once for a single bounded follow-up
# attempt; ordinary event traffic never sets it, so a down Redis cannot spin.
_marker_rearm_requested = False
_MAX_PENDING_GAPS = 512


class RateLimitReviewError(ValueError):
    """Invalid advisory rate-limit review decision."""


# ── Configuration helpers ───────────────────────────────────────────────────


def _metrics_enabled() -> bool:
    return bool(getattr(settings, "RATE_LIMIT_METRICS_ENABLED", True))


def _flush_interval() -> float:
    try:
        return max(0.05, float(getattr(settings, "RATE_LIMIT_METRICS_FLUSH_INTERVAL_SECONDS", 0.5)))
    except (TypeError, ValueError):
        return 0.5


def _write_timeout() -> float:
    try:
        return max(0.005, float(getattr(settings, "RATE_LIMIT_METRICS_WRITE_TIMEOUT_SECONDS", 0.4)))
    except (TypeError, ValueError):
        return 0.4


def _max_buffered_events() -> int:
    try:
        return max(16, int(getattr(settings, "RATE_LIMIT_METRICS_MAX_BUFFERED_EVENTS", 2048)))
    except (TypeError, ValueError):
        return 2048


def _sanitize_marker_reason(reason: Any) -> str:
    text = str(reason or "").strip()
    if text and _SAFE_MARKER_REASON.fullmatch(text):
        return text
    return "degraded"


# ── State / worker lifecycle ────────────────────────────────────────────────


def reset_state() -> None:
    """Reset in-process buffers/markers (used by tests and worker reloads)."""
    global _degraded_at, _degraded_reason, _last_degraded_log
    global _last_write_failure_log, _pending_degraded_reason, _pending_degraded_at
    global _worker_task, _worker_loop, _flushing, _marker_rearm_requested
    task = _worker_task
    if task is not None and not task.done():
        try:
            task.cancel()
        except Exception:
            pass
    _worker_task = None
    _worker_loop = None
    _flushing = False
    _marker_rearm_requested = False
    _counts_buffer.clear()
    _clients_buffer.clear()
    _recent_buffer.clear()
    _pending_gap_buckets.clear()
    _pending_degraded_reason = None
    _pending_degraded_at = None
    _degraded_at = None
    _degraded_reason = None
    _last_degraded_log = 0.0
    _last_write_failure_log = 0.0


def _mark_degraded(reason: str) -> None:
    """Record a limiter fail-open event locally; never log raw identifiers."""
    global _degraded_at, _degraded_reason, _last_degraded_log
    now = time.monotonic()
    _degraded_at = now
    _degraded_reason = _sanitize_marker_reason(reason)
    if now - _last_degraded_log >= DEGRADED_WARN_INTERVAL:
        _last_degraded_log = now
        logger.warning(
            "Rate-limit limiter failed OPEN (%s); requests allowed while Redis is unavailable/slow",
            _degraded_reason,
        )


def degraded_recently() -> bool:
    if _degraded_at is None:
        return False
    return (time.monotonic() - _degraded_at) < DEGRADED_WINDOW_SECONDS


def _note_write_failure(reason: str) -> None:
    global _last_write_failure_log
    safe_reason = _sanitize_marker_reason(reason)
    now = time.monotonic()
    if now - _last_write_failure_log >= WRITE_FAILURE_WARN_INTERVAL:
        _last_write_failure_log = now
        logger.warning(
            "Rate-limit metric write failed (%s); affected windows marked partial",
            safe_reason,
        )


def _queue_degraded_marker(reason: str, *, queued_at: float | None = None) -> None:
    global _pending_degraded_reason, _pending_degraded_at
    _pending_degraded_reason = _sanitize_marker_reason(reason)
    _pending_degraded_at = time.time() if queued_at is None else float(queued_at)


def _queue_gap_bucket(window: str, index: int, reason: str) -> None:
    key = (window, index)
    if key in _pending_gap_buckets:
        return
    if len(_pending_gap_buckets) >= _MAX_PENDING_GAPS:
        return
    _pending_gap_buckets[key] = _sanitize_marker_reason(reason)


def _queue_gap_for_event(window: str, index: int, reason: str) -> None:
    _queue_gap_bucket(window, index, reason)


async def mark_limiter_fail_open(reason: str) -> None:
    """Record that a limiter path failed open without blocking the request.

    The local marker makes this process's dashboard explicitly ``unavailable``
    immediately. The shared Redis marker (60s TTL) is only queued here and is
    persisted by the existing bounded background flusher (or a later flush),
    so a slow or down Redis never adds latency after fail-open.
    """
    global _marker_rearm_requested
    safe_reason = _sanitize_marker_reason(reason)
    _mark_degraded(safe_reason)
    _queue_degraded_marker(safe_reason)
    if not _metrics_enabled():
        return
    if redis_manager.redis_client is None:
        return
    # Best-effort worker scheduling only; it never touches Redis inline and
    # keeps the pending marker if the eventual flush fails. If a worker is
    # already active, the in-flight flush may have snapshotted before this
    # marker was queued; allow one bounded post-failure follow-up for it.
    if _ensure_worker():
        _marker_rearm_requested = True


# ── Hashing and sanitisation ────────────────────────────────────────────────


@lru_cache(maxsize=8)
def _derive_client_hash_key(secret: str) -> bytes:
    return hmac.new(
        secret.encode("utf-8"),
        b"latexy.rate-limit.metrics.client-hash.key.v1",
        hashlib.sha256,
    ).digest()


def _client_hash_key() -> bytes | None:
    configured = (getattr(settings, "RATE_LIMIT_METRICS_HMAC_KEY", "") or "").strip()
    if configured:
        return _derive_client_hash_key(configured)
    fallback = (
        getattr(settings, "BETTER_AUTH_SECRET", "")
        or getattr(settings, "JWT_SECRET_KEY", "")
        or ""
    ).strip()
    if not fallback:
        return None
    return _derive_client_hash_key(fallback)


def hash_client_id(client_id: str | None) -> str | None:
    """Return a truncated keyed HMAC-SHA256 hash for client metrics/reviews.

    Falls back to omitting the hash when no server secret is configured rather
    than storing an unkeyed digest of a low-entropy address.
    """
    if not isinstance(client_id, str) or not client_id.strip():
        return None
    key = _client_hash_key()
    if key is None:
        return None
    digest = hmac.new(key, client_id.encode("utf-8"), hashlib.sha256).hexdigest()
    return digest[:CLIENT_HASH_LENGTH]


def sanitize_request_id(value: Any) -> str | None:
    """Accept only strict canonical UUID request ids."""
    canonical = canonical_uuid(value)
    if canonical is None:
        return None
    if canonical in {".", ".."} or not _REQUEST_ID_PATTERN.fullmatch(canonical):
        return None
    return canonical


def _clean_path(path: str | None) -> str:
    raw = (path or "").split("?", 1)[0].split("#", 1)[0]
    parts = [part for part in raw.split("/") if part]
    return "/" + "/".join(parts)


def sanitize_route_bucket(label: str | None, *, category: str = "http") -> str:
    """Collapse anything outside the allowlisted labels to a bounded fallback."""
    if isinstance(label, str) and label in ALLOWED_ROUTE_BUCKETS:
        return label
    return "byok:other" if category == "byok" else "default:other"


def route_bucket_for_path(
    path: str | None,
    *,
    category: str = "http",
    operation: str | None = None,
) -> str:
    """Map a request path to a bounded route/bucket label (no raw path stored)."""
    if category == "byok":
        if operation in BYOK_LIMITS:
            return f"byok:{operation}"
        return "byok:other"
    clean = _clean_path(path)
    if clean in _LIGHTWEIGHT_ROUTE_PATHS:
        return "lightweight:bootstrap"
    if clean in _INTEGRATION_ROUTE_PATHS:
        return "integration:connect"
    for prefixes, label in _DEFAULT_ROUTE_PREFIXES:
        for prefix in prefixes:
            if clean == prefix or clean.startswith(prefix + "/"):
                return label
    return "default:other"


def _bucket_for(window: str, moment: float) -> int:
    return int(moment) // WINDOW_SECONDS[window]


def _keys(window: str, bucket: int) -> dict[str, str]:
    prefix = f"{KEY_PREFIX}:{window}:{bucket}"
    return {
        "counts": f"{prefix}:counts",
        "clients_total": f"{prefix}:clients_total",
        "clients_blocked": f"{prefix}:clients_blocked",
        "clients_allowed": f"{prefix}:clients_allowed",
        "recent_429": f"{prefix}:recent_429",
    }


def _gap_key(window: str, bucket: int) -> str:
    return f"{GAP_KEY_PREFIX}:{window}:{bucket}"


def _iso(moment: float) -> str:
    return datetime.fromtimestamp(moment, tz=timezone.utc).isoformat()


def _to_int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _to_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="ignore")
    return str(value)


def _to_optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = _to_text(value).strip()
    return text or None


def _rate(blocked: int, total: int) -> float:
    return round(blocked / total, 4) if total > 0 else 0.0


# ── Log link template validation ────────────────────────────────────────────


def _log_link_config() -> tuple[str | None, dict[str, Any]]:
    """Validate an operator-configured log URL template; never fabricate one."""
    raw = os.environ.get("OBSERVABILITY_LOG_URL_TEMPLATE", "").strip()
    if not raw:
        raw = str(getattr(settings, "OBSERVABILITY_LOG_URL_TEMPLATE", "") or "").strip()
    if not raw:
        return None, {
            "available": False,
            "configured": False,
            "detail": "Log link template is not configured",
        }
    placeholder_count = raw.count("{request_id}")
    if placeholder_count == 0:
        return None, {
            "available": False,
            "configured": True,
            "detail": "Log link template is missing the {request_id} placeholder",
        }
    if placeholder_count > 1:
        return None, {
            "available": False,
            "configured": True,
            "detail": "Log link template must contain {request_id} exactly once",
        }
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return None, {
            "available": False,
            "configured": True,
            "detail": "Log link template must not contain whitespace or control characters",
        }
    probe = raw.replace("{request_id}", "00000000-0000-0000-0000-000000000000")
    try:
        parsed = urlsplit(probe)
    except ValueError:
        parsed = None
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None, {
            "available": False,
            "configured": True,
            "detail": "Log link template must be an http(s) URL",
        }
    if parsed.username is not None or parsed.password is not None:
        return None, {
            "available": False,
            "configured": True,
            "detail": "Log link template must not contain URL userinfo",
        }
    if not parsed.hostname:
        return None, {
            "available": False,
            "configured": True,
            "detail": "Log link template must include a hostname",
        }
    # The placeholder must live in the path/query/fragment, never in the authority.
    try:
        authority = raw.split("://", 1)[1].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    except IndexError:
        authority = ""
    if "{request_id}" in authority or "{request_id}" in parsed.netloc:
        return None, {
            "available": False,
            "configured": True,
            "detail": "Log link template placeholder must not be in the hostname",
        }
    return raw, {"available": True, "configured": True, "detail": None}


def _log_url(template: str | None, request_id: str) -> str | None:
    if not template:
        return None
    canonical = sanitize_request_id(request_id)
    if canonical is None or canonical in {".", ".."}:
        return None
    return template.replace("{request_id}", quote(canonical, safe=""))


# ── Batched, off-request-path metric collection ─────────────────────────────


def _make_pipeline(redis: Any) -> Any:
    try:
        return redis.pipeline(transaction=False)
    except TypeError:
        return redis.pipeline()


def _has_pending() -> bool:
    return bool(
        _counts_buffer
        or _clients_buffer
        or _recent_buffer
        or _pending_gap_buckets
        or _pending_degraded_reason
    )


def buffer_size() -> int:
    """Return the number of coalesced entries currently buffered."""
    return (
        len(_counts_buffer)
        + len(_clients_buffer)
        + sum(len(ids) for ids in _recent_buffer.values())
        + len(_pending_gap_buckets)
    )


def _ensure_worker() -> bool:
    """Ensure a background flush worker exists.

    Returns True when an existing live worker was already active, meaning the
    caller's new work may have missed its current in-flight snapshot.
    """
    global _worker_task, _worker_loop
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    if _worker_task is not None and not _worker_task.done():
        return True
    _worker_loop = loop
    _worker_task = loop.create_task(_worker_loop_fn())
    return False


async def _worker_loop_fn() -> None:
    global _worker_task, _worker_loop, _marker_rearm_requested
    current = asyncio.current_task()
    try:
        while _has_pending():
            await asyncio.sleep(_flush_interval())
            if not _has_pending():
                break
            ok = await flush_pending()
            if not ok:
                # Failed events were converted to pending gap markers and are
                # persisted on recovery; stop this worker so it cannot spin on a
                # down/slow Redis and leak a long-lived background task. Only a
                # degraded marker queued while this worker was active earns one
                # bounded follow-up attempt; the flag is consumed so a second
                # failure stops instead of retrying forever.
                if _marker_rearm_requested:
                    _marker_rearm_requested = False
                    if _pending_degraded_reason and _has_pending():
                        continue
                break
            if _pending_degraded_reason is None:
                # Anything queued while active has now been persisted; a later
                # unrelated flush failure must not trigger a stale rearm.
                _marker_rearm_requested = False
    except asyncio.CancelledError:
        raise
    finally:
        if _worker_task is current:
            _worker_task = None
            _worker_loop = None
            _marker_rearm_requested = False


def enqueue_outcome(
    *,
    client_id: str | None,
    route_bucket: str | None,
    outcome: str,
    category: str = "http",
    request_id: str | None = None,
    now: float | None = None,
    schedule_worker: bool = True,
) -> bool:
    """Queue one outcome into the bounded in-process aggregator (non-blocking)."""
    try:
        if not _metrics_enabled():
            return False
        if outcome not in {"allowed", "blocked"}:
            return False
        category_label = "byok" if category == "byok" else "http"
        bucket_label = sanitize_route_bucket(route_bucket, category=category_label)
        moment = float(now if now is not None else time.time())
        minute_index = _bucket_for("minute", moment)
        hour_index = _bucket_for("hour", moment)
        max_entries = _max_buffered_events()

        count_key = (minute_index, hour_index, outcome, category_label, bucket_label)
        if count_key not in _counts_buffer and len(_counts_buffer) >= max_entries:
            _queue_gap_for_event("minute", minute_index, "buffer_overflow")
            _queue_gap_for_event("hour", hour_index, "buffer_overflow")
            _note_write_failure("buffer_overflow")
            return False
        _counts_buffer[count_key] = _counts_buffer.get(count_key, 0) + 1

        client_hash = hash_client_id(client_id)
        if client_hash:
            client_key = (minute_index, hour_index, outcome, client_hash)
            if client_key in _clients_buffer:
                _clients_buffer[client_key] += 1
            elif len(_clients_buffer) < max_entries:
                _clients_buffer[client_key] = 1
            else:
                _queue_gap_for_event("minute", minute_index, "buffer_overflow")
                _queue_gap_for_event("hour", hour_index, "buffer_overflow")
                _note_write_failure("buffer_overflow")

        if outcome == "blocked":
            safe_request_id = sanitize_request_id(request_id)
            if safe_request_id:
                recent_key = (minute_index, hour_index)
                if recent_key in _recent_buffer or len(_recent_buffer) < max_entries:
                    ids = _recent_buffer.setdefault(recent_key, [])
                    if safe_request_id not in ids:
                        ids.insert(0, safe_request_id)
                        if len(ids) > MAX_RECENT_429:
                            del ids[MAX_RECENT_429:]
                else:
                    _queue_gap_for_event("minute", minute_index, "buffer_overflow")
                    _queue_gap_for_event("hour", hour_index, "buffer_overflow")

        if schedule_worker:
            _ensure_worker()
        return True
    except Exception as exc:
        _note_write_failure(type(exc).__name__)
        return False


def _take_snapshot() -> dict[str, Any]:
    global _pending_degraded_reason, _pending_degraded_at
    snapshot = {
        "counts": dict(_counts_buffer),
        "clients": dict(_clients_buffer),
        "recent": {key: list(ids) for key, ids in _recent_buffer.items()},
        "gaps": dict(_pending_gap_buckets),
        "degraded": (_pending_degraded_reason, _pending_degraded_at),
    }
    _counts_buffer.clear()
    _clients_buffer.clear()
    _recent_buffer.clear()
    _pending_gap_buckets.clear()
    _pending_degraded_reason = None
    _pending_degraded_at = None
    return snapshot


def _snapshot_has_data(snapshot: Mapping[str, Any]) -> bool:
    return bool(
        snapshot.get("counts")
        or snapshot.get("clients")
        or snapshot.get("recent")
        or snapshot.get("gaps")
        or (snapshot.get("degraded") and snapshot["degraded"][0])
    )


def _add_marker_ops(
    pipe: Any,
    gaps: Mapping[tuple[str, int], str],
    degraded: tuple[str | None, float | None],
) -> None:
    for (window, index), reason in gaps.items():
        pipe.set(_gap_key(window, index), _sanitize_marker_reason(reason), ex=WINDOW_TTL_SECONDS[window])
    reason, marker_at = degraded
    if reason and marker_at is not None:
        age = max(0.0, time.time() - float(marker_at))
        if age < DEGRADED_TTL_SECONDS:
            pipe.set(
                DEGRADED_KEY,
                _sanitize_marker_reason(reason),
                ex=max(1, int(DEGRADED_TTL_SECONDS - age)),
            )


def _add_batch_ops(pipe: Any, snapshot: Mapping[str, Any]) -> None:
    counts: Mapping[tuple[int, int, str, str, str], int] = snapshot.get("counts") or {}
    for window in ("minute", "hour"):
        per_bucket: dict[int, dict[str, int]] = {}
        for (minute_index, hour_index, outcome, category_label, bucket_label), amount in counts.items():
            index = minute_index if window == "minute" else hour_index
            fields = per_bucket.setdefault(index, {})
            fields[f"total:{outcome}"] = fields.get(f"total:{outcome}", 0) + int(amount)
            category_field = f"category:{category_label}:{outcome}"
            fields[category_field] = fields.get(category_field, 0) + int(amount)
            route_field = f"route:{bucket_label}:{outcome}"
            fields[route_field] = fields.get(route_field, 0) + int(amount)
        for index, fields in per_bucket.items():
            keys = _keys(window, index)
            for field, amount in fields.items():
                if amount:
                    pipe.hincrby(keys["counts"], field, amount)
            pipe.expire(keys["counts"], WINDOW_TTL_SECONDS[window])

    clients: Mapping[tuple[int, int, str, str], int] = snapshot.get("clients") or {}
    for window in ("minute", "hour"):
        per_bucket_clients: dict[int, dict[str, list[int]]] = {}
        for (minute_index, hour_index, outcome, client_hash), amount in clients.items():
            index = minute_index if window == "minute" else hour_index
            entry = per_bucket_clients.setdefault(index, {}).setdefault(client_hash, [0, 0])
            if outcome == "allowed":
                entry[0] += int(amount)
            else:
                entry[1] += int(amount)
        for index, entries in per_bucket_clients.items():
            keys = _keys(window, index)
            ttl = WINDOW_TTL_SECONDS[window]
            for client_hash, (allowed_count, blocked_count) in entries.items():
                total_count = allowed_count + blocked_count
                if total_count <= 0:
                    continue
                pipe.zincrby(keys["clients_total"], total_count, client_hash)
                if allowed_count:
                    pipe.zincrby(keys["clients_allowed"], allowed_count, client_hash)
                if blocked_count:
                    pipe.zincrby(keys["clients_blocked"], blocked_count, client_hash)
            trim_stop = -(CLIENT_TRACKING_HARD_CAP + 1)
            for set_key in (keys["clients_total"], keys["clients_blocked"], keys["clients_allowed"]):
                pipe.zremrangebyrank(set_key, 0, trim_stop)
                pipe.expire(set_key, ttl)

    recent: Mapping[tuple[int, int], list[str]] = snapshot.get("recent") or {}
    for (minute_index, hour_index), ids in recent.items():
        for window, index in (("minute", minute_index), ("hour", hour_index)):
            keys = _keys(window, index)
            seen_local: set[str] = set()
            for request_id in reversed(ids):
                safe_id = sanitize_request_id(request_id)
                if safe_id is None or safe_id in seen_local:
                    continue
                seen_local.add(safe_id)
                pipe.lpush(keys["recent_429"], safe_id)
            pipe.ltrim(keys["recent_429"], 0, MAX_RECENT_429 - 1)
            pipe.expire(keys["recent_429"], WINDOW_TTL_SECONDS[window])

    _add_marker_ops(pipe, snapshot.get("gaps") or {}, snapshot.get("degraded") or (None, None))


def _restore_failed_snapshot(snapshot: Mapping[str, Any], reason: str) -> None:
    safe_reason = _sanitize_marker_reason(reason)
    for minute_index, hour_index, _outcome, _category, _bucket in snapshot.get("counts") or {}:
        _queue_gap_bucket("minute", minute_index, safe_reason)
        _queue_gap_bucket("hour", hour_index, safe_reason)
    for minute_index, hour_index, _outcome, _client_hash in snapshot.get("clients") or {}:
        _queue_gap_bucket("minute", minute_index, safe_reason)
        _queue_gap_bucket("hour", hour_index, safe_reason)
    for minute_index, hour_index in snapshot.get("recent") or {}:
        _queue_gap_bucket("minute", minute_index, safe_reason)
        _queue_gap_bucket("hour", hour_index, safe_reason)
    for (window, index), old_reason in (snapshot.get("gaps") or {}).items():
        _queue_gap_bucket(window, index, old_reason or safe_reason)
    degraded_reason, degraded_at = snapshot.get("degraded") or (None, None)
    if degraded_reason and degraded_at is not None:
        # Snapshotting clears the pending marker, so any marker present now was
        # queued while this flush was in flight and is newer. Never overwrite it
        # with the older snapshot value.
        if not (_pending_degraded_reason or _pending_degraded_at is not None):
            age = max(0.0, time.time() - float(degraded_at))
            if age < DEGRADED_TTL_SECONDS:
                _queue_degraded_marker(degraded_reason, queued_at=float(degraded_at))
    _note_write_failure(safe_reason)


async def _execute_snapshot(redis: Any, snapshot: Mapping[str, Any], timeout: float) -> None:
    pipe = _make_pipeline(redis)
    _add_batch_ops(pipe, snapshot)
    await asyncio.wait_for(pipe.execute(), timeout=timeout)


async def flush_pending(*, timeout: float | None = None) -> bool:
    """Flush buffered metrics/markers within a bounded Redis timeout."""
    global _flushing
    if not _metrics_enabled():
        _counts_buffer.clear()
        _clients_buffer.clear()
        _recent_buffer.clear()
        return False
    while _flushing:
        await asyncio.sleep(0.001)
    snapshot = _take_snapshot()
    if not _snapshot_has_data(snapshot):
        return True
    _flushing = True
    try:
        redis = redis_manager.redis_client
        if redis is None:
            _restore_failed_snapshot(snapshot, "redis_unavailable")
            return False
        budget = _write_timeout() if timeout is None else max(0.005, float(timeout))
        try:
            await _execute_snapshot(redis, snapshot, budget)
        except Exception as exc:
            reason = (
                "write_timeout"
                if isinstance(exc, (asyncio.TimeoutError, TimeoutError))
                else type(exc).__name__
            )
            _restore_failed_snapshot(snapshot, reason)
            return False
        return True
    finally:
        _flushing = False


async def record_outcome(
    *,
    client_id: str | None,
    route_bucket: str | None,
    outcome: str,
    category: str = "http",
    request_id: str | None = None,
    now: float | None = None,
) -> bool:
    """Best-effort record of one outcome, flushing within the write budget.

    Middleware uses :func:`enqueue_outcome` directly so responses never wait on
    Redis. This convenience entry point remains for callers/tests that need a
    deterministic immediate flush, and still honours the bounded timeout.
    """
    enqueued = enqueue_outcome(
        client_id=client_id,
        route_bucket=route_bucket,
        outcome=outcome,
        category=category,
        request_id=request_id,
        now=now,
        schedule_worker=False,
    )
    if not enqueued:
        if outcome not in {"allowed", "blocked"}:
            return False
        # Buffer overflow queued a gap marker; still attempt a bounded flush so
        # pending gap markers can be persisted.
        await flush_pending()
        return False
    return await flush_pending()


async def _persist_pending_markers(redis: Any, timeout: float) -> None:
    global _pending_degraded_reason, _pending_degraded_at
    gaps = dict(_pending_gap_buckets)
    degraded = (_pending_degraded_reason, _pending_degraded_at)
    if not gaps and not (degraded[0] and degraded[1] is not None):
        return
    pipe = _make_pipeline(redis)
    _add_marker_ops(pipe, gaps, degraded)
    await asyncio.wait_for(pipe.execute(), timeout=timeout)
    for key, reason in gaps.items():
        if _pending_gap_buckets.get(key) == reason:
            _pending_gap_buckets.pop(key, None)
    if (
        degraded[0]
        and degraded[1] is not None
        and _pending_degraded_reason == degraded[0]
        and _pending_degraded_at == degraded[1]
    ):
        _pending_degraded_reason = None
        _pending_degraded_at = None


# ── Dashboard read model ────────────────────────────────────────────────────


def _byok_configured() -> dict[str, dict[str, Any]]:
    return {
        operation: {
            "calls": int(config["calls"]),
            "window_seconds": int(config["window"]),
            "route_bucket": f"byok:{operation}",
        }
        for operation, config in BYOK_LIMITS.items()
    }


def _privacy_metadata() -> dict[str, Any]:
    return {
        "raw_identifiers_exposed": False,
        "client_identifiers": "hmac_sha256_keyed_truncated_12_hex",
        "client_hash_secret_configured": _client_hash_key() is not None,
        "request_ids": "server_validated_uuid_only",
        "route_labels": "allowlisted_route_buckets",
        "minimum_cohort_size": MIN_COHORT_SIZE,
        "review_mode": "advisory_audited_only",
    }


def _notes() -> list[str]:
    return [
        "Client identifiers are HMAC-SHA256 hashes keyed with a server secret and "
        "truncated to 12 hex characters; raw IP addresses, tokens, user agents and "
        "unkeyed reversible hashes are never stored or shown.",
        "Route and bucket labels come from a fixed allowlist returned by this endpoint "
        "and never include raw paths or query strings.",
        "Top client rows are suppressed while fewer than 5 distinct clients are "
        "observed in the selected window. Client tracking is bounded with delayed "
        "trimming so newly arriving heavy hitters are not evicted immediately.",
        "Only server-validated canonical UUID request ids are stored for recent 429 "
        "drill-down; arbitrary client-supplied X-Request-ID values are replaced.",
        "Windows with failed metric writes are marked partial; limiter fail-open "
        "events mark the dashboard unavailable instead of zero-filling counts.",
        "Review decisions are advisory only and never mutate rate-limit counters, "
        "limiter configuration or allowlists.",
    ]


def _suppression(
    *,
    distinct_clients: int | None,
    visible_clients: int,
    applied: bool | None = None,
) -> dict[str, Any]:
    if distinct_clients is None:
        is_suppressed = False
    elif applied is not None:
        is_suppressed = applied
    else:
        is_suppressed = 0 < distinct_clients < MIN_COHORT_SIZE
    return {
        "applied": is_suppressed,
        "reason": "client_cohort_below_minimum" if is_suppressed else None,
        "minimum_cohort_size": MIN_COHORT_SIZE,
        "distinct_clients": distinct_clients,
        "visible_clients": visible_clients,
        "max_top_clients": MAX_TOP_CLIENTS,
    }


def _unavailable_payload(
    *, window: str, moment: float, reason: str | None
) -> dict[str, Any]:
    _, log_links = _log_link_config()
    index = _bucket_for(window, moment)
    bucket_start = index * WINDOW_SECONDS[window]
    bucket_end = bucket_start + WINDOW_SECONDS[window]
    generated_at = _iso(moment)
    return {
        "generated_at": generated_at,
        "window": window,
        "window_seconds": WINDOW_SECONDS[window],
        "bucket_start": _iso(bucket_start),
        "bucket_end": _iso(bucket_end),
        "status": "unavailable",
        "fail_open": True,
        "degraded": True,
        "degrade_reason": reason or "redis_unavailable",
        "detail": (
            "Rate-limit metrics are unavailable; rate limiting remains fail-open. "
            "Counts are omitted rather than zero-filled."
        ),
        "partial": False,
        "gap": {"detected": False, "reason": None, "detail": None},
        "freshness": {
            "available": False,
            "bucket_start": _iso(bucket_start),
            "bucket_end": _iso(bucket_end),
            "age_seconds": max(0, int(moment - bucket_start)),
            "ttl_seconds": WINDOW_TTL_SECONDS[window],
            "generated_at": generated_at,
        },
        "totals": None,
        "by_route": [],
        "top_clients": [],
        "byok": {
            "configured": _byok_configured(),
            "observed": None,
            "observed_available": False,
        },
        "recent_429": [],
        "log_links": log_links,
        "allowed_route_buckets": list(ROUTE_BUCKET_CHOICES),
        "suppression": _suppression(distinct_clients=None, visible_clients=0, applied=False),
        "privacy": _privacy_metadata(),
        "notes": _notes(),
    }


async def get_dashboard(
    window: str = "minute", *, now: float | None = None
) -> dict[str, Any]:
    """Read the aggregated dashboard for the current minute/hour bucket."""
    if window not in WINDOW_SECONDS:
        raise ValueError("window must be 'minute' or 'hour'")
    moment = float(now if now is not None else time.time())
    if not _metrics_enabled():
        return _unavailable_payload(window=window, moment=moment, reason="metrics_disabled")
    redis = redis_manager.redis_client
    if redis is None:
        return _unavailable_payload(window=window, moment=moment, reason="redis_unavailable")
    # Persist locally-retained gap/degraded markers after a recovery so shared
    # dashboards on other instances can report the partial/degraded window too.
    if _pending_gap_buckets or _pending_degraded_reason:
        try:
            await _persist_pending_markers(redis, _write_timeout())
        except Exception:
            pass
    if degraded_recently():
        return _unavailable_payload(
            window=window,
            moment=moment,
            reason=_degraded_reason or "limiter_fail_open",
        )

    index = _bucket_for(window, moment)
    keys = _keys(window, index)
    gap_key = _gap_key(window, index)
    try:
        ping = getattr(redis, "ping", None)
        if ping is not None:
            await ping()
        read_pipe = _make_pipeline(redis)
        read_pipe.hgetall(keys["counts"])
        read_pipe.zrevrange(keys["clients_blocked"], 0, MAX_TOP_CLIENTS - 1, withscores=True)
        read_pipe.zcard(keys["clients_total"])
        read_pipe.lrange(keys["recent_429"], 0, MAX_RECENT_429 - 1)
        read_pipe.get(DEGRADED_KEY)
        read_pipe.get(gap_key)
        counts_raw, blocked_raw, distinct_raw, recent_raw, degraded_raw, gap_raw = await read_pipe.execute()
    except Exception as exc:
        return _unavailable_payload(
            window=window, moment=moment, reason=type(exc).__name__
        )

    shared_degraded = _to_optional_text(degraded_raw)
    if shared_degraded:
        return _unavailable_payload(
            window=window,
            moment=moment,
            reason=_sanitize_marker_reason(shared_degraded),
        )
    gap_reason_text = _to_optional_text(gap_raw)
    gap_detected = gap_reason_text is not None
    gap_reason = _sanitize_marker_reason(gap_reason_text) if gap_detected else None

    counts: dict[str, int] = {}
    if isinstance(counts_raw, Mapping):
        for raw_key, raw_value in counts_raw.items():
            counts[_to_text(raw_key)] = _to_int(raw_value)

    allowed = counts.get("total:allowed", 0)
    blocked = counts.get("total:blocked", 0)
    total = allowed + blocked

    by_route: list[dict[str, Any]] = []
    for label in ROUTE_BUCKET_CHOICES:
        route_allowed = counts.get(f"route:{label}:allowed", 0)
        route_blocked = counts.get(f"route:{label}:blocked", 0)
        route_total = route_allowed + route_blocked
        if route_total <= 0:
            continue
        by_route.append(
            {
                "route_bucket": label,
                "category": "byok" if label in BYOK_ROUTE_BUCKETS or label == "byok:other" else "http",
                "allowed": route_allowed,
                "blocked": route_blocked,
                "total": route_total,
                "rate_429": _rate(route_blocked, route_total),
            }
        )
    by_route.sort(key=lambda row: (-row["total"], row["route_bucket"]))

    distinct_clients = _to_int(distinct_raw)
    suppression = _suppression(
        distinct_clients=distinct_clients,
        visible_clients=0,
    )
    top_clients: list[dict[str, Any]] = []
    candidates: list[tuple[str, int]] = []
    if isinstance(blocked_raw, (list, tuple)):
        for item in blocked_raw:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                member, score = item
            else:
                continue
            member_text = _to_text(member)
            score_int = _to_int(score)
            if not CLIENT_HASH_PATTERN.fullmatch(member_text) or score_int <= 0:
                continue
            candidates.append((member_text, score_int))
    if not suppression["applied"] and candidates:
        try:
            score_pipe = _make_pipeline(redis)
            for member, _score in candidates:
                score_pipe.zscore(keys["clients_allowed"], member)
            allowed_scores = await score_pipe.execute()
        except Exception as exc:
            return _unavailable_payload(
                window=window, moment=moment, reason=type(exc).__name__
            )
        for position, (member, blocked_score) in enumerate(candidates):
            allowed_score = (
                _to_int(allowed_scores[position])
                if isinstance(allowed_scores, (list, tuple))
                and position < len(allowed_scores)
                else 0
            )
            top_clients.append(
                {
                    "client_hash": member,
                    "blocked": blocked_score,
                    "allowed": allowed_score,
                    "total": blocked_score + allowed_score,
                }
            )
    suppression["visible_clients"] = len(top_clients)

    observed: dict[str, dict[str, Any]] = {}
    for operation in BYOK_OPERATION_ORDER:
        label = f"byok:{operation}"
        op_allowed = counts.get(f"route:{label}:allowed", 0)
        op_blocked = counts.get(f"route:{label}:blocked", 0)
        op_total = op_allowed + op_blocked
        observed[operation] = {
            "allowed": op_allowed,
            "blocked": op_blocked,
            "total": op_total,
            "rate_429": _rate(op_blocked, op_total),
        }

    template, log_links = _log_link_config()
    recent_429: list[dict[str, Any]] = []
    seen_request_ids: set[str] = set()
    if isinstance(recent_raw, (list, tuple)):
        for raw_id in recent_raw:
            rid = sanitize_request_id(_to_text(raw_id))
            if rid is None or rid in seen_request_ids:
                continue
            seen_request_ids.add(rid)
            recent_429.append(
                {
                    "request_id": rid,
                    "log_url": _log_url(template, rid),
                }
            )

    bucket_start = index * WINDOW_SECONDS[window]
    bucket_end = bucket_start + WINDOW_SECONDS[window]
    generated_at = _iso(moment)
    partial = gap_detected
    status = "partial" if partial else "ok"
    detail = (
        "Partial rate-limit metrics: metric writes failed during part of this "
        "window, so counts may be incomplete."
        if partial
        else None
    )
    return {
        "generated_at": generated_at,
        "window": window,
        "window_seconds": WINDOW_SECONDS[window],
        "bucket_start": _iso(bucket_start),
        "bucket_end": _iso(bucket_end),
        "status": status,
        "fail_open": False,
        "degraded": partial,
        "degrade_reason": gap_reason,
        "detail": detail,
        "partial": partial,
        "gap": {
            "detected": partial,
            "reason": gap_reason,
            "detail": detail,
        },
        "freshness": {
            "available": True,
            "bucket_start": _iso(bucket_start),
            "bucket_end": _iso(bucket_end),
            "age_seconds": max(0, int(moment - bucket_start)),
            "ttl_seconds": WINDOW_TTL_SECONDS[window],
            "generated_at": generated_at,
        },
        "totals": {
            "allowed": allowed,
            "blocked": blocked,
            "total": total,
            "rate_429": _rate(blocked, total),
            "http": {
                "allowed": counts.get("category:http:allowed", 0),
                "blocked": counts.get("category:http:blocked", 0),
            },
            "byok": {
                "allowed": counts.get("category:byok:allowed", 0),
                "blocked": counts.get("category:byok:blocked", 0),
            },
        },
        "by_route": by_route,
        "top_clients": top_clients,
        "byok": {
            "configured": _byok_configured(),
            "observed": observed,
            "observed_available": True,
        },
        "recent_429": recent_429,
        "log_links": log_links,
        "allowed_route_buckets": list(ROUTE_BUCKET_CHOICES),
        "suppression": suppression,
        "privacy": _privacy_metadata(),
        "notes": _notes(),
    }


# ── Advisory review workflow ────────────────────────────────────────────────


def _reason_has_identifier(text: str) -> bool:
    if _EMAIL_RE.search(text) or _IPV4_RE.search(text):
        return True
    if _IPV6_CANDIDATE_RE.search(text):
        for match in _IPV6_CANDIDATE_RE.finditer(text):
            candidate = match.group(0).strip("[]().,;")
            try:
                ipaddress.ip_address(candidate)
                return True
            except ValueError:
                continue
    for raw_token in re.split(r"[\s,;()\[\]{}<>\"']+", text):
        token = raw_token.strip(".,;:")
        if not token:
            continue
        lowered = token.lower()
        if lowered.startswith(("ip:", "user:")):
            return True
        try:
            ipaddress.ip_address(token.strip("[]"))
            return True
        except ValueError:
            pass
    return False


def validate_review_reason_text(value: str | None) -> str:
    """Normalize and validate an advisory review reason.

    Rejects raw IP addresses, email addresses and raw client identifiers so the
    permanent audit log cannot become a PII store.
    """
    cleaned = " ".join((value or "").split())
    if len(cleaned) < _SAFE_REASON_MIN:
        raise RateLimitReviewError("A reason of at least 3 characters is required")
    if len(cleaned) > MAX_REVIEW_REASON:
        raise RateLimitReviewError(
            f"reason must be at most {MAX_REVIEW_REASON} characters"
        )
    if _reason_has_identifier(cleaned):
        raise RateLimitReviewError(
            "reason must not contain IP addresses, email addresses or raw client identifiers"
        )
    return cleaned


def _validate_bucket_start(
    window: str,
    bucket_start: Any,
    *,
    now: float | None = None,
) -> tuple[int, str]:
    if bucket_start is None or (isinstance(bucket_start, str) and not bucket_start.strip()):
        raise RateLimitReviewError("bucket_start is required")
    if isinstance(bucket_start, datetime):
        parsed = bucket_start
    elif isinstance(bucket_start, str):
        candidate = bucket_start.strip()
        try:
            parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
        except ValueError as exc:
            raise RateLimitReviewError("bucket_start must be an ISO-8601 timestamp") from exc
    else:
        raise RateLimitReviewError("bucket_start must be an ISO-8601 timestamp")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    else:
        parsed = parsed.astimezone(timezone.utc)
    timestamp = parsed.timestamp()
    seconds = WINDOW_SECONDS[window]
    if timestamp < 0 or abs(timestamp - round(timestamp)) > 1e-6:
        raise RateLimitReviewError("bucket_start must align with the window bucket")
    rounded = int(round(timestamp))
    if rounded % seconds != 0:
        raise RateLimitReviewError(
            f"bucket_start must be aligned to a {seconds}-second UTC {window} bucket"
        )
    if now is not None and rounded > float(now) + 1.0:
        raise RateLimitReviewError("bucket_start cannot be in the future")
    return rounded // seconds, _iso(float(rounded))


def _clean_review_reason(value: str | None) -> str:
    return validate_review_reason_text(value)


async def _observe_review_target(
    *,
    client_hash: str,
    route_bucket: str,
    window: str,
    bucket_index: int,
) -> dict[str, Any]:
    redis = redis_manager.redis_client
    if redis is None:
        return {
            "observed": False,
            "observed_client": False,
            "observed_route": False,
            "observation": "redis_unavailable",
        }
    keys = _keys(window, bucket_index)
    try:
        pipe = _make_pipeline(redis)
        pipe.hgetall(keys["counts"])
        pipe.zscore(keys["clients_total"], client_hash)
        pipe.zscore(keys["clients_blocked"], client_hash)
        pipe.zscore(keys["clients_allowed"], client_hash)
        counts_raw, total_score, blocked_score, allowed_score = await asyncio.wait_for(
            pipe.execute(), timeout=max(0.25, _write_timeout())
        )
    except Exception:
        return {
            "observed": False,
            "observed_client": False,
            "observed_route": False,
            "observation": "redis_unavailable",
        }
    counts: dict[str, int] = {}
    if isinstance(counts_raw, Mapping):
        for raw_key, raw_value in counts_raw.items():
            counts[_to_text(raw_key)] = _to_int(raw_value)
    route_total = counts.get(f"route:{route_bucket}:allowed", 0) + counts.get(
        f"route:{route_bucket}:blocked", 0
    )
    observed_route = route_total > 0
    observed_client = any(score is not None for score in (total_score, blocked_score, allowed_score))
    observed = bool(observed_client and observed_route)
    if observed:
        observation = "observed"
    elif not observed_client and not observed_route:
        observation = "client_and_route_not_observed"
    elif not observed_client:
        observation = "client_not_observed"
    else:
        observation = "route_not_observed"
    return {
        "observed": observed,
        "observed_client": observed_client,
        "observed_route": observed_route,
        "observation": observation,
    }


def _validate_review_fields(
    *,
    client_hash: str | None,
    route_bucket: str | None,
    window: str | None,
    decision: str | None,
    reason: str | None,
    confirm: bool,
    bucket_start: Any = None,
    now: float | None = None,
) -> tuple[str, str, str, str, str, int, str]:
    normalized_hash = (client_hash or "").strip().lower()
    if not CLIENT_HASH_PATTERN.fullmatch(normalized_hash):
        raise RateLimitReviewError(
            "client_hash must be a 12-character lowercase hex digest"
        )
    if route_bucket not in ALLOWED_ROUTE_BUCKETS:
        raise RateLimitReviewError(
            "route_bucket must be an allowlisted route/bucket label"
        )
    if window not in WINDOW_SECONDS:
        raise RateLimitReviewError("window must be minute or hour")
    if decision not in REVIEW_DECISIONS:
        raise RateLimitReviewError("decision must be false_positive or expected")
    if confirm is not True:
        raise RateLimitReviewError("confirm=true is required for a review decision")
    cleaned_reason = _clean_review_reason(reason)
    bucket_index, bucket_start_iso = _validate_bucket_start(window, bucket_start, now=now)
    return (
        normalized_hash,
        route_bucket,
        window,
        decision,
        cleaned_reason,
        bucket_index,
        bucket_start_iso,
    )


def _safe_review_reason_display(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if _reason_has_identifier(value):
        return "[redacted: identifier removed]"
    return value


def _review_summary(row: models.AdminAuditLog) -> dict[str, Any]:
    metadata = row.event_metadata if isinstance(row.event_metadata, Mapping) else {}
    decision = metadata.get("decision")
    if decision not in REVIEW_DECISIONS:
        decision = None
    route_bucket = metadata.get("route_bucket")
    if route_bucket not in ALLOWED_ROUTE_BUCKETS:
        route_bucket = None
    window = metadata.get("window")
    if window not in WINDOW_SECONDS:
        window = None
    bucket_start = metadata.get("bucket_start")
    if not isinstance(bucket_start, str):
        bucket_start = None
    target_id = row.target_id if isinstance(row.target_id, str) else None
    client_hash = (
        target_id if target_id and CLIENT_HASH_PATTERN.fullmatch(target_id) else None
    )
    return {
        "id": row.id,
        "action": row.action,
        "target_type": row.target_type,
        "target_id": client_hash,
        "client_hash": client_hash,
        "actor_user_id": row.actor_user_id,
        "decision": decision,
        "route_bucket": route_bucket,
        "window": window,
        "bucket_start": bucket_start,
        "observed": bool(metadata.get("observed", False)),
        "observed_client": bool(metadata.get("observed_client", False)),
        "observed_route": bool(metadata.get("observed_route", False)),
        "observation": metadata.get("observation"),
        "reason": _safe_review_reason_display(row.reason),
        "request_id": sanitize_request_id(row.request_id),
        "advisory_only": True,
        "limiter_mutated": False,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


async def list_reviews(
    db: AsyncSession,
    *,
    limit: int = DEFAULT_REVIEW_PAGE,
    offset: int = 0,
) -> dict[str, Any]:
    bounded_limit = max(1, min(int(limit), MAX_REVIEW_PAGE))
    bounded_offset = max(0, int(offset))
    where = models.AdminAuditLog.action == REVIEW_ACTION
    total = int(
        (
            await db.execute(
                select(func.count())
                .select_from(models.AdminAuditLog)
                .where(where)
            )
        ).scalar_one()
    )
    rows = (
        (
            await db.execute(
                select(models.AdminAuditLog)
                .where(where)
                .order_by(
                    models.AdminAuditLog.created_at.desc(),
                    models.AdminAuditLog.id.desc(),
                )
                .limit(bounded_limit)
                .offset(bounded_offset)
            )
        )
        .scalars()
        .all()
    )
    items = [_review_summary(row) for row in rows]
    return {
        "items": items,
        "total": total,
        "limit": bounded_limit,
        "offset": bounded_offset,
        "has_more": bounded_offset + len(items) < total,
        "action": REVIEW_ACTION,
        "advisory_only": True,
        "notes": [
            "Review decisions are advisory only. They are written to the "
            "append-only admin audit log and never mutate rate-limit counters, "
            "limiter configuration or allowlists.",
            "Only keyed HMAC client hashes, allowlisted route/bucket labels and "
            "window bucket starts are returned; raw IP addresses, tokens, emails "
            "and user agents are not stored.",
        ],
    }


async def create_review(
    db: AsyncSession,
    *,
    client_hash: str | None,
    route_bucket: str | None,
    window: str | None,
    decision: str | None,
    reason: str | None,
    confirm: bool,
    actor: AdminActor,
    bucket_start: Any = None,
    request=None,
    now: float | None = None,
) -> dict[str, Any]:
    validated_now = float(now if now is not None else time.time())
    (
        normalized_hash,
        checked_bucket,
        checked_window,
        checked_decision,
        cleaned_reason,
        bucket_index,
        bucket_start_iso,
    ) = _validate_review_fields(
        client_hash=client_hash,
        route_bucket=route_bucket,
        window=window,
        decision=decision,
        reason=reason,
        confirm=confirm,
        bucket_start=bucket_start,
        now=validated_now,
    )
    observation = await _observe_review_target(
        client_hash=normalized_hash,
        route_bucket=checked_bucket,
        window=checked_window,
        bucket_index=bucket_index,
    )
    row = await record_admin_audit(
        db,
        actor=actor,
        action=REVIEW_ACTION,
        target_type=REVIEW_TARGET_TYPE,
        target_id=normalized_hash,
        reason=cleaned_reason,
        before=None,
        after={
            "decision": checked_decision,
            "route_bucket": checked_bucket,
            "window": checked_window,
            "bucket_start": bucket_start_iso,
            "observed": observation["observed"],
            "observed_client": observation["observed_client"],
            "observed_route": observation["observed_route"],
            "observation": observation["observation"],
            "advisory_only": True,
            "limiter_mutated": False,
        },
        metadata={
            "decision": checked_decision,
            "route_bucket": checked_bucket,
            "window": checked_window,
            "bucket_start": bucket_start_iso,
            "observed": observation["observed"],
            "observed_client": observation["observed_client"],
            "observed_route": observation["observed_route"],
            "observation": observation["observation"],
            "client_ref": normalized_hash,
            "advisory_only": True,
            "limiter_mutated": False,
        },
        request=request,
        commit=True,
    )
    return {
        "id": row.id,
        "action": row.action,
        "target_type": row.target_type,
        "target_id": normalized_hash,
        "client_hash": normalized_hash,
        "actor_user_id": row.actor_user_id,
        "decision": checked_decision,
        "route_bucket": checked_bucket,
        "window": checked_window,
        "bucket_start": bucket_start_iso,
        "observed": observation["observed"],
        "observed_client": observation["observed_client"],
        "observed_route": observation["observed_route"],
        "observation": observation["observation"],
        "reason": cleaned_reason,
        "request_id": sanitize_request_id(row.request_id),
        "advisory_only": True,
        "limiter_mutated": False,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
