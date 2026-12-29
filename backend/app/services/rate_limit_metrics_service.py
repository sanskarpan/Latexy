"""Privacy-safe rate-limit operations metrics and advisory review log.

The middleware writes only bounded, hashed aggregates to Redis:

* counters keyed by UTC minute and hour windows and an allowlisted
  route/bucket label (never raw paths or query strings);
* sorted sets of truncated SHA-256 client hashes, capped per window;
* a bounded list of opaque request ids for recent 429 responses;
* short TTLs so minute windows expire quickly and hour windows stay bounded.

The dashboard is read-only. If Redis is unavailable or a metric write failed
recently, reads return an explicit ``status='unavailable'`` / ``fail_open=true``
payload instead of zero-filling counters. Middleware behaviour is unchanged:
rate limiting remains fail-open and best-effort telemetry never raises.

Review decisions are advisory only. They are written to ``admin_audit_log`` and
never mutate rate-limit counters, allowlists or limiter configuration. Raw IP
addresses, bearer tokens, session tokens and user agents are never stored or
returned by this module.
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Literal, Mapping
from urllib.parse import quote, urlsplit

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.logging import get_logger
from ..core.redis import redis_manager
from ..database import models
from .admin_audit_service import AdminActor, record_admin_audit

logger = get_logger(__name__)

WindowName = Literal["minute", "hour"]
Outcome = Literal["allowed", "blocked"]
Decision = Literal["false_positive", "expected"]

WINDOW_SECONDS: dict[str, int] = {"minute": 60, "hour": 3600}
WINDOW_TTL_SECONDS: dict[str, int] = {"minute": 120, "hour": 7200}

KEY_PREFIX = "rate_limit_metrics:v1"
MAX_TRACKED_CLIENTS = 500
MAX_TOP_CLIENTS = 10
MAX_RECENT_429 = 50
MIN_COHORT_SIZE = 5
CLIENT_HASH_LENGTH = 12
MAX_REVIEW_REASON = 500
MAX_REVIEW_PAGE = 100
DEFAULT_REVIEW_PAGE = 50
DEGRADED_WINDOW_SECONDS = 60.0
DEGRADED_WARN_INTERVAL = 60.0

REVIEW_ACTION = "rate_limit.review"
REVIEW_TARGET_TYPE = "rate_limit_client"
REVIEW_DECISIONS: frozenset[str] = frozenset({"false_positive", "expected"})

CLIENT_HASH_PATTERN = re.compile(r"^[0-9a-f]{12}$")
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_SAFE_REASON_MIN = 3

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

_degraded_at: float | None = None
_degraded_reason: str | None = None
_last_degraded_log: float = 0.0


class RateLimitReviewError(ValueError):
    """Invalid advisory rate-limit review decision."""


def reset_state() -> None:
    """Reset in-process degraded markers (used by tests and worker reloads)."""
    global _degraded_at, _degraded_reason, _last_degraded_log
    _degraded_at = None
    _degraded_reason = None
    _last_degraded_log = 0.0


def _mark_degraded(reason: str) -> None:
    """Record that a metric write/read failed; never log raw identifiers."""
    global _degraded_at, _degraded_reason, _last_degraded_log
    now = time.monotonic()
    _degraded_at = now
    _degraded_reason = reason
    if now - _last_degraded_log >= DEGRADED_WARN_INTERVAL:
        _last_degraded_log = now
        logger.warning(
            "Rate-limit metrics unavailable (%s); rate limiting remains fail-open",
            reason,
        )


def degraded_recently() -> bool:
    if _degraded_at is None:
        return False
    return (time.monotonic() - _degraded_at) < DEGRADED_WINDOW_SECONDS


def hash_client_id(client_id: str | None) -> str | None:
    """Return the truncated SHA-256 hash used for client metrics/reviews."""
    if not isinstance(client_id, str) or not client_id.strip():
        return None
    return hashlib.sha256(client_id.encode("utf-8")).hexdigest()[:CLIENT_HASH_LENGTH]


def sanitize_request_id(value: Any) -> str | None:
    """Keep opaque request ids only when they match the bounded safe charset."""
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or not REQUEST_ID_PATTERN.fullmatch(candidate):
        return None
    # Never let a caller smuggle a raw IP address through X-Request-ID.
    candidate_for_ip_check = (
        candidate[3:] if candidate.lower().startswith("ip:") else candidate
    )
    try:
        ipaddress.ip_address(candidate_for_ip_check)
        return None
    except ValueError:
        pass
    return candidate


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


def _rate(blocked: int, total: int) -> float:
    return round(blocked / total, 4) if total > 0 else 0.0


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
    if "{request_id}" not in raw:
        return None, {
            "available": False,
            "configured": True,
            "detail": "Log link template is missing the {request_id} placeholder",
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
    return raw, {"available": True, "configured": True, "detail": None}


def _log_url(template: str | None, request_id: str) -> str | None:
    if not template:
        return None
    return template.replace("{request_id}", quote(request_id, safe=""))


async def record_outcome(
    *,
    client_id: str | None,
    route_bucket: str | None,
    outcome: str,
    category: str = "http",
    request_id: str | None = None,
    now: float | None = None,
) -> bool:
    """Best-effort increment of minute/hour rate-limit counters.

    Never raises: telemetry failures must not change the middleware's
    fail-open behaviour. Returns True when both window updates were queued.
    """
    try:
        if outcome not in {"allowed", "blocked"}:
            return False
        category_label = "byok" if category == "byok" else "http"
        bucket_label = sanitize_route_bucket(route_bucket, category=category_label)
        redis = redis_manager.redis_client
        if redis is None:
            _mark_degraded("redis_unavailable")
            return False
        moment = float(now if now is not None else time.time())
        client_hash = hash_client_id(client_id)
        safe_rid = sanitize_request_id(request_id) if outcome == "blocked" else None
        pipe = redis.pipeline()
        for window in ("minute", "hour"):
            index = _bucket_for(window, moment)
            keys = _keys(window, index)
            ttl = WINDOW_TTL_SECONDS[window]
            counts = keys["counts"]
            pipe.hincrby(counts, f"total:{outcome}", 1)
            pipe.hincrby(counts, f"category:{category_label}:{outcome}", 1)
            pipe.hincrby(counts, f"route:{bucket_label}:{outcome}", 1)
            pipe.expire(counts, ttl)
            if client_hash:
                pipe.zincrby(keys["clients_total"], 1, client_hash)
                target_set = (
                    keys["clients_blocked"] if outcome == "blocked" else keys["clients_allowed"]
                )
                pipe.zincrby(target_set, 1, client_hash)
                for set_key in (
                    keys["clients_total"],
                    keys["clients_blocked"],
                    keys["clients_allowed"],
                ):
                    pipe.zremrangebyrank(set_key, 0, -(MAX_TRACKED_CLIENTS + 1))
                    pipe.expire(set_key, ttl)
            if outcome == "blocked" and safe_rid:
                pipe.lpush(keys["recent_429"], safe_rid)
                pipe.ltrim(keys["recent_429"], 0, MAX_RECENT_429 - 1)
                pipe.expire(keys["recent_429"], ttl)
        await pipe.execute()
        return True
    except Exception as exc:
        _mark_degraded(type(exc).__name__)
        return False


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
        "client_identifiers": "sha256_truncated_12_hex",
        "route_labels": "allowlisted_route_buckets",
        "minimum_cohort_size": MIN_COHORT_SIZE,
        "review_mode": "advisory_audited_only",
    }


def _notes() -> list[str]:
    return [
        "Client identifiers are SHA-256 hashed and truncated to 12 hex characters; "
        "raw IP addresses, tokens and user agents are never stored or shown.",
        "Route and bucket labels come from a fixed allowlist and never include raw "
        "paths or query strings.",
        "Top client rows are suppressed while fewer than 5 distinct clients are "
        "observed in the selected window.",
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
    template, log_links = _log_link_config()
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
        "log_link_template": template,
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
    redis = redis_manager.redis_client
    if redis is None:
        _mark_degraded("redis_unavailable")
        return _unavailable_payload(
            window=window, moment=moment, reason="redis_unavailable"
        )
    if degraded_recently():
        return _unavailable_payload(
            window=window,
            moment=moment,
            reason=_degraded_reason or "recent_fail_open",
        )

    index = _bucket_for(window, moment)
    keys = _keys(window, index)
    try:
        ping = getattr(redis, "ping", None)
        if ping is not None:
            await ping()
        read_pipe = redis.pipeline()
        read_pipe.hgetall(keys["counts"])
        read_pipe.zrevrange(
            keys["clients_blocked"], 0, MAX_TOP_CLIENTS - 1, withscores=True
        )
        read_pipe.zcard(keys["clients_total"])
        read_pipe.lrange(keys["recent_429"], 0, MAX_RECENT_429 - 1)
        counts_raw, blocked_raw, distinct_raw, recent_raw = await read_pipe.execute()
    except Exception as exc:
        _mark_degraded(type(exc).__name__)
        return _unavailable_payload(
            window=window, moment=moment, reason=type(exc).__name__
        )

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
            score_pipe = redis.pipeline()
            for member, _score in candidates:
                score_pipe.zscore(keys["clients_allowed"], member)
            allowed_scores = await score_pipe.execute()
        except Exception as exc:
            _mark_degraded(type(exc).__name__)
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
    if isinstance(recent_raw, (list, tuple)):
        for raw_id in recent_raw:
            rid = sanitize_request_id(_to_text(raw_id))
            if rid is None:
                continue
            recent_429.append(
                {
                    "request_id": rid,
                    "log_url": _log_url(template, rid),
                }
            )

    bucket_start = index * WINDOW_SECONDS[window]
    bucket_end = bucket_start + WINDOW_SECONDS[window]
    generated_at = _iso(moment)
    return {
        "generated_at": generated_at,
        "window": window,
        "window_seconds": WINDOW_SECONDS[window],
        "bucket_start": _iso(bucket_start),
        "bucket_end": _iso(bucket_end),
        "status": "ok",
        "fail_open": False,
        "degraded": False,
        "detail": None,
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
        "log_link_template": template,
        "suppression": suppression,
        "privacy": _privacy_metadata(),
        "notes": _notes(),
    }


# ── Advisory review workflow ────────────────────────────────────────────────


def _clean_review_reason(value: str | None) -> str:
    cleaned = " ".join((value or "").split())
    if len(cleaned) < _SAFE_REASON_MIN:
        raise RateLimitReviewError("A reason of at least 3 characters is required")
    if len(cleaned) > MAX_REVIEW_REASON:
        raise RateLimitReviewError(
            f"reason must be at most {MAX_REVIEW_REASON} characters"
        )
    return cleaned


def _validate_review_fields(
    *,
    client_hash: str | None,
    route_bucket: str | None,
    window: str | None,
    decision: str | None,
    reason: str | None,
    confirm: bool,
) -> tuple[str, str, str, str, str]:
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
    return normalized_hash, route_bucket, window, decision, cleaned_reason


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
        "reason": row.reason,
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
            "Only truncated client hashes and allowlisted route/bucket labels are "
            "returned; raw IP addresses, tokens and user agents are not stored.",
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
    request=None,
) -> dict[str, Any]:
    normalized_hash, checked_bucket, checked_window, checked_decision, cleaned_reason = (
        _validate_review_fields(
            client_hash=client_hash,
            route_bucket=route_bucket,
            window=window,
            decision=decision,
            reason=reason,
            confirm=confirm,
        )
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
            "advisory_only": True,
            "limiter_mutated": False,
        },
        metadata={
            "decision": checked_decision,
            "route_bucket": checked_bucket,
            "window": checked_window,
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
        "reason": cleaned_reason,
        "request_id": sanitize_request_id(row.request_id),
        "advisory_only": True,
        "limiter_mutated": False,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
