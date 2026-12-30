"""Server-side allowlisted HogQL query templates for admin analytics (#2169).

The admin browser never supplies HogQL or SQL. It chooses one of the static
templates below and a small set of validated parameters. This module builds
the query from fixed SQL fragments, rejects writes/DDL/multi-statements and
PII tables/columns as defense in depth, calls the PostHog query API with a
server-only personal API key, enforces timeout/size/row limits, suppresses
small aggregate groups, and returns aggregate-only rows.

The personal API key is read only from settings and is never logged, returned,
stored in audit rows, or placed in a client-visible response. Upstream error
bodies are never echoed or logged.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

import httpx

from ..core.config import settings
from ..core.logging import get_logger
from ..core.redis import redis_manager

logger = get_logger(__name__)

MIN_COHORT_SIZE = 5
MAX_ROWS = 200
MIN_DAYS = 1
MAX_DAYS = 90
DEFAULT_DAYS = 30
# Week 4 retention needs at least five weeks after a cohort week starts, so a
# four-week window can never produce a mature week-4 value. Require at least
# eight weeks (and allow up to twelve) so early cohorts are eligible.
MIN_WEEKS = 8
MAX_WEEKS = 12
DEFAULT_WEEKS = 8
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_RESPONSE_BYTES = 256 * 1024
HARD_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
DEFAULT_RATE_LIMIT_PER_MINUTE = 20
RATE_LIMIT_WINDOW_SECONDS = 60
DENIAL_AUDIT_LIMIT_PER_MINUTE = 5
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_TEMPLATE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,48}$")
_PARAM_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_PROJECT_ID_RE = re.compile(r"^[0-9]{1,20}$")

ALLOWED_TABLES = frozenset({"events", "session_replay_events"})

# Read-only statement guard. Static templates only emit SELECT statements.
_FORBIDDEN_SQL_RE = re.compile(
    r"\b("
    r"insert|update|delete|drop|alter|create|truncate|grant|revoke|merge|copy|"
    r"call|execute|attach|detach|replace|rename|vacuum|analyze|optimize|system|"
    r"set|use|outfile|dumpfile|kill|load|prepare|deallocate|lock|unlock|comment|"
    r"begin|commit|rollback|savepoint|release|pragma"
    r")\b",
    re.IGNORECASE,
)
# Direct identifiers, document/content columns and PostHog person tables. The
# opaque distinct_id is only ever used inside aggregate count(DISTINCT ...)
# expressions and is never projected into results.
_FORBIDDEN_PII_RE = re.compile(
    r"\b("
    r"person|persons|person_distinct_id|person_distinct_id2|person_properties|"
    r"person_overrides|groups|group_members|cohort_people|cohorts|"
    r"email|emails|phone|phone_number|name|first_name|last_name|full_name|"
    r"address|ip|ip_address|resume|resumes|latex|content|prompt|prompts|"
    r"document|documents|cover_letter|job_description|salary|ssn|birth|"
    r"password|secret|token|api_key"
    r")\b",
    re.IGNORECASE,
)
_TABLE_REF_RE = re.compile(r"\b(?:from|join)\s+([a-z_][a-z0-9_.]*)", re.IGNORECASE)
_LIMIT_RE = re.compile(r"\bLIMIT\s+(\d+)\b", re.IGNORECASE)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Static event label -> PostHog event name. Values are never taken from input.
TREND_EVENTS: dict[str, str] = {
    "compilation_tracked": "compilation_tracked",
    "optimization_tracked": "optimization_tracked",
    "checkout_started": "checkout_started",
    "feature_used": "feature_used",
    "page_view": "$pageview",
    "$pageview": "$pageview",
    "backend_signup": "backend_signup",
    "backend_resume_created": "backend_resume_created",
    "backend_compile": "backend_compile",
    "backend_optimize": "backend_optimize",
    "backend_export": "backend_export",
    "backend_payment_succeeded": "backend_payment_succeeded",
}

_ACTIVATION_STEPS: tuple[tuple[str, str, str], ...] = (
    ("signup", "Signup", "backend_signup"),
    ("first_resume", "First resume", "backend_resume_created"),
    ("first_compile", "First compile", "backend_compile"),
    ("first_export", "First export", "backend_export"),
    ("first_optimize", "First AI optimize", "backend_optimize"),
    ("first_paid", "First paid", "backend_payment_succeeded"),
)


class AdminHogQLError(Exception):
    """Base error with a fixed, safe code and generic message."""

    code = "hogql_error"
    status_code = 400
    default_message = "Admin HogQL request failed."

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.default_message)


class HogQLValidationError(AdminHogQLError):
    code = "invalid_query"
    status_code = 422
    default_message = "Invalid HogQL query request."


class HogQLUnknownTemplateError(HogQLValidationError):
    code = "unknown_template"
    default_message = "Unknown HogQL template."


class UnsafeHogQLQuery(HogQLValidationError):
    code = "unsafe_query"
    default_message = "Query rejected by the read-only SQL safety policy."


class HogQLNotConfigured(AdminHogQLError):
    code = "not_configured"
    status_code = 503
    default_message = "PostHog admin queries are not configured on this server."


class HogQLRateLimited(AdminHogQLError):
    code = "rate_limited"
    status_code = 429
    default_message = "Admin HogQL query rate limit exceeded."


class HogQLTimeout(AdminHogQLError):
    code = "upstream_timeout"
    status_code = 504
    default_message = "PostHog query timed out."


class HogQLResponseTooLarge(AdminHogQLError):
    code = "response_too_large"
    status_code = 502
    default_message = "PostHog response exceeded the allowed size."


class HogQLUpstreamError(AdminHogQLError):
    code = "upstream_error"
    status_code = 502
    default_message = "PostHog query failed."


def assert_safe_hogql(sql: str) -> None:
    """Validate that a generated HogQL string is a single read-only SELECT.

    Raises :class:`UnsafeHogQLQuery` for multi-statements, comments, writes or
    DDL, PII/unknown tables or columns, wildcard projections, and missing or
    excessive limits. Dynamic request input is never interpolated into SQL, so
    this is a second line of defense around the static template builders.
    """

    if not isinstance(sql, str) or not sql.strip():
        raise UnsafeHogQLQuery("Query must be a non-empty SELECT statement.")
    if len(sql) > 6000:
        raise UnsafeHogQLQuery("Query exceeds the static template size bound.")
    if ";" in sql:
        raise UnsafeHogQLQuery("Multiple statements and statement separators are not allowed.")
    if "--" in sql or "/*" in sql or "*/" in sql:
        raise UnsafeHogQLQuery("SQL comments are not allowed in templates.")
    if _CONTROL_RE.search(sql):
        raise UnsafeHogQLQuery("Control characters are not allowed in templates.")

    normalized = " ".join(sql.split())
    if not re.match(r"^SELECT\b", normalized, re.IGNORECASE):
        raise UnsafeHogQLQuery("Only read-only SELECT templates are allowed.")
    if re.search(r"\bSELECT\s+\*", normalized, re.IGNORECASE) or re.search(
        r"(?<![0-9A-Za-z_])[A-Za-z_][A-Za-z0-9_]*\.\*", normalized
    ):
        raise UnsafeHogQLQuery("Wildcard projections are not allowed.")
    if _FORBIDDEN_SQL_RE.search(normalized):
        raise UnsafeHogQLQuery("Writes, DDL and administrative statements are not allowed.")
    if _FORBIDDEN_PII_RE.search(normalized):
        raise UnsafeHogQLQuery("PII tables or columns are not allowed in admin templates.")
    # ``distinct_id`` is permitted only inside aggregate count(DISTINCT ...).
    outside_aggregate_id = re.sub(
        r"count\s*\(\s*distinct\s+(?:distinct_id|if\([^)]*distinct_id[^)]*\))\s*\)",
        "",
        normalized,
        flags=re.IGNORECASE,
    )
    outside_aggregate_id = re.sub(
        r"group\s+by\s+distinct_id\b",
        "",
        outside_aggregate_id,
        flags=re.IGNORECASE,
    )
    if re.search(r"\bdistinct_id\b", outside_aggregate_id, re.IGNORECASE):
        raise UnsafeHogQLQuery("Raw distinct identifiers may not be projected.")

    tables = {match.group(1).lower() for match in _TABLE_REF_RE.finditer(normalized)}
    if not tables or not tables <= ALLOWED_TABLES:
        raise UnsafeHogQLQuery("Only allowlisted aggregate analytics tables may be queried.")
    limit_match = _LIMIT_RE.search(normalized)
    if limit_match is None:
        raise UnsafeHogQLQuery("A bounded LIMIT clause is required.")
    if int(limit_match.group(1)) > MAX_ROWS:
        raise UnsafeHogQLQuery("Query limit exceeds the server row bound.")


def _validate_params_object(params: Mapping[str, Any] | None) -> dict[str, Any]:
    if params is None:
        return {}
    if not isinstance(params, Mapping):
        raise HogQLValidationError("params must be an object.")
    if len(params) > 8:
        raise HogQLValidationError("Too many query parameters.")
    clean: dict[str, Any] = {}
    for key, value in params.items():
        if not isinstance(key, str) or not _PARAM_KEY_RE.fullmatch(key):
            raise HogQLValidationError("Unexpected query parameter name.")
        clean[key] = value
    return clean


def _reject_extra_params(params: Mapping[str, Any], allowed: set[str]) -> None:
    if set(params) - allowed:
        raise HogQLValidationError("Unexpected query parameter.")


def _int_param(
    params: Mapping[str, Any],
    name: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    if name not in params or params[name] is None:
        return default
    value = params[name]
    if isinstance(value, bool) or not isinstance(value, int):
        raise HogQLValidationError(f"{name} must be an integer.")
    if value < minimum or value > maximum:
        raise HogQLValidationError(f"{name} must be between {minimum} and {maximum}.")
    return value


def _event_param(params: Mapping[str, Any], *, default: str = "compilation_tracked") -> tuple[str, str]:
    key = params.get("event", default)
    if not isinstance(key, str) or key not in TREND_EVENTS:
        raise HogQLValidationError("event is not in the server-side allowlist.")
    return key, TREND_EVENTS[key]


def _normalize_funnel(params: Mapping[str, Any]) -> dict[str, Any]:
    params = _validate_params_object(params)
    _reject_extra_params(params, {"days"})
    return {"days": _int_param(params, "days", default=DEFAULT_DAYS, minimum=MIN_DAYS, maximum=MAX_DAYS)}


def _normalize_trends(params: Mapping[str, Any]) -> dict[str, Any]:
    params = _validate_params_object(params)
    _reject_extra_params(params, {"days", "event"})
    event_key, _event = _event_param(params)
    return {
        "days": _int_param(params, "days", default=DEFAULT_DAYS, minimum=MIN_DAYS, maximum=MAX_DAYS),
        "event": event_key,
    }


def _normalize_retention(params: Mapping[str, Any]) -> dict[str, Any]:
    params = _validate_params_object(params)
    _reject_extra_params(params, {"weeks", "event"})
    event_key, _event = _event_param(params)
    return {
        "weeks": _int_param(params, "weeks", default=DEFAULT_WEEKS, minimum=MIN_WEEKS, maximum=MAX_WEEKS),
        "event": event_key,
    }


def _normalize_window(params: Mapping[str, Any]) -> dict[str, Any]:
    params = _validate_params_object(params)
    _reject_extra_params(params, {"days"})
    return {"days": _int_param(params, "days", default=DEFAULT_DAYS, minimum=MIN_DAYS, maximum=MAX_DAYS)}


def _day_window_start(days: int) -> str:
    """Start of the first UTC calendar day in an inclusive N-day window."""

    return f"toStartOfDay(now()) - INTERVAL {days - 1} DAY"


def _build_funnel_sql(params: Mapping[str, Any], limit: int) -> str:
    days = int(params["days"])
    conditional_counts = ",\n    ".join(
        f"count(DISTINCT if(event = '{event_name}', distinct_id, NULL)) AS {key}"
        for key, _label, event_name in _ACTIVATION_STEPS
    )
    event_names = ", ".join(f"'{event_name}'" for _key, _label, event_name in _ACTIVATION_STEPS)
    return (
        "SELECT\n"
        f"    {conditional_counts}\n"
        "FROM events\n"
        f"WHERE event IN ({event_names})\n"
        f"  AND timestamp >= {_day_window_start(days)}\n"
        f"LIMIT {min(limit, 1)}"
    )


def _build_trends_sql(params: Mapping[str, Any], limit: int) -> str:
    days = int(params["days"])
    event_name = TREND_EVENTS[str(params["event"])]
    return (
        "SELECT\n"
        "    toString(toDate(timestamp)) AS day,\n"
        "    count() AS events,\n"
        "    count(DISTINCT distinct_id) AS users\n"
        "FROM events\n"
        f"WHERE event = '{event_name}'\n"
        f"  AND timestamp >= {_day_window_start(days)}\n"
        "GROUP BY day\n"
        "ORDER BY day DESC\n"
        f"LIMIT {limit}"
    )


def _build_retention_sql(params: Mapping[str, Any], limit: int) -> str:
    weeks = int(params["weeks"])
    event_name = TREND_EVENTS[str(params["event"])]
    # Cohorts are first-seen-in-window users grouped by week. The window is
    # aligned to week boundaries and includes the current partial week. Week 1
    # is eligible only after the cohort week plus one full follow-up week has
    # elapsed; week 4 after the cohort week plus four follow-up weeks.
    return (
        "SELECT\n"
        "    toString(toDate(cohort_start)) AS cohort_week,\n"
        "    count() AS cohort_users,\n"
        "    countIf(last_seen >= first_seen + INTERVAL 7 DAY) AS retained_week_1,\n"
        "    countIf(last_seen >= first_seen + INTERVAL 28 DAY) AS retained_week_4,\n"
        "    if(cohort_start + INTERVAL 2 WEEK <= now(), 1, 0) AS week_1_eligible,\n"
        "    if(cohort_start + INTERVAL 5 WEEK <= now(), 1, 0) AS week_4_eligible\n"
        "FROM (\n"
        "    SELECT\n"
        "        min(timestamp) AS first_seen,\n"
        "        max(timestamp) AS last_seen,\n"
        "        toStartOfWeek(min(timestamp)) AS cohort_start\n"
        "    FROM events\n"
        f"    WHERE event = '{event_name}'\n"
        f"      AND timestamp >= toStartOfWeek(now()) - INTERVAL {weeks - 1} WEEK\n"
        "    GROUP BY distinct_id\n"
        ")\n"
        "GROUP BY cohort_start\n"
        "ORDER BY cohort_start DESC\n"
        f"LIMIT {limit}"
    )


def _build_replay_health_sql(params: Mapping[str, Any], limit: int) -> str:
    days = int(params["days"])
    return (
        "SELECT\n"
        "    toString(toDate(start_time)) AS day,\n"
        "    count() AS replays,\n"
        "    count(DISTINCT distinct_id) AS users,\n"
        "    sum(active_milliseconds) AS active_ms,\n"
        "    sum(console_error_count) AS console_errors,\n"
        "    sum(click_count) AS clicks,\n"
        "    sum(keypress_count) AS keypresses\n"
        "FROM session_replay_events\n"
        f"WHERE start_time >= {_day_window_start(days)}\n"
        "GROUP BY day\n"
        "ORDER BY day DESC\n"
        f"LIMIT {limit}"
    )


def _build_replay_errors_sql(params: Mapping[str, Any], limit: int) -> str:
    days = int(params["days"])
    return (
        "SELECT\n"
        "    toString(toDate(timestamp)) AS day,\n"
        "    count() AS errors,\n"
        "    count(DISTINCT distinct_id) AS users\n"
        "FROM events\n"
        "WHERE event = '$exception'\n"
        f"  AND timestamp >= {_day_window_start(days)}\n"
        "GROUP BY day\n"
        "ORDER BY day DESC\n"
        f"LIMIT {limit}"
    )


@dataclass(frozen=True)
class HogQLTemplate:
    id: str
    label: str
    description: str
    category: str
    columns: tuple[str, ...]
    row_limit: int
    normalize: Callable[[Mapping[str, Any]], dict[str, Any]]
    build_sql: Callable[[Mapping[str, Any], int], str]
    min_cohort_size: int = MIN_COHORT_SIZE
    upstream_columns: tuple[str, ...] | None = None


TEMPLATES: dict[str, HogQLTemplate] = {
    "activation_funnel": HogQLTemplate(
        id="activation_funnel",
        label="Activation milestones (independent counts)",
        description=(
            "Independent distinct-user counts for the fixed activation milestones; "
            "this is not an ordered funnel and users may appear in multiple steps."
        ),
        category="funnel",
        columns=("step", "label", "count", "suppressed"),
        row_limit=10,
        normalize=_normalize_funnel,
        build_sql=_build_funnel_sql,
        upstream_columns=tuple(key for key, _label, _event in _ACTIVATION_STEPS),
    ),
    "event_trends": HogQLTemplate(
        id="event_trends",
        label="Event trends",
        description="Daily aggregate counts for one allowlisted product event.",
        category="trends",
        columns=("day", "events", "users"),
        row_limit=90,
        normalize=_normalize_trends,
        build_sql=_build_trends_sql,
    ),
    "weekly_retention": HogQLTemplate(
        id="weekly_retention",
        label="Weekly retention",
        description=(
            "Weekly cohorts first seen in the selected window with aggregate week-1 "
            "and week-4 return counts; immature cohorts are marked not yet eligible."
        ),
        category="retention",
        columns=("cohort_week", "cohort_users", "retained_week_1", "retained_week_4"),
        row_limit=12,
        normalize=_normalize_retention,
        build_sql=_build_retention_sql,
        upstream_columns=(
            "cohort_week",
            "cohort_users",
            "retained_week_1",
            "retained_week_4",
            "week_1_eligible",
            "week_4_eligible",
        ),
    ),
    "replay_health": HogQLTemplate(
        id="replay_health",
        label="Replay health",
        description="Daily aggregate session-replay metadata and console error counts.",
        category="replay",
        columns=(
            "day",
            "replays",
            "users",
            "active_ms",
            "console_errors",
            "clicks",
            "keypresses",
        ),
        row_limit=90,
        normalize=_normalize_window,
        build_sql=_build_replay_health_sql,
    ),
    "replay_errors": HogQLTemplate(
        id="replay_errors",
        label="Replay errors",
        description="Daily aggregate client exception counts without messages or person data.",
        category="replay",
        columns=("day", "errors", "users"),
        row_limit=90,
        normalize=_normalize_window,
        build_sql=_build_replay_errors_sql,
    ),
}


@dataclass(frozen=True)
class ValidatedQuery:
    template: HogQLTemplate
    params: dict[str, Any]
    sql: str
    params_hash: str


def canonical_params_hash(params: Mapping[str, Any] | None) -> str:
    """Hash only normalized/bounded parameters; never include the secret key."""

    try:
        encoded = json.dumps(
            params if params is not None else {},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )[:4096]
    except (TypeError, ValueError):
        encoded = "{}"
    return hashlib.sha256(encoded.encode("utf-8", errors="replace")).hexdigest()


def safe_template_id(template_id: Any) -> str:
    if isinstance(template_id, str) and _TEMPLATE_ID_RE.fullmatch(template_id):
        return template_id
    return "invalid"


def validate_query_request(template_id: Any, params: Mapping[str, Any] | None) -> ValidatedQuery:
    """Validate an allowlisted template id and strict template parameters."""

    if not isinstance(template_id, str) or not _TEMPLATE_ID_RE.fullmatch(template_id):
        raise HogQLUnknownTemplateError("Unknown HogQL template.")
    template = TEMPLATES.get(template_id)
    if template is None:
        raise HogQLUnknownTemplateError("Unknown HogQL template.")
    # Reject SQL/DDL-looking raw input early with the same safe validation error.
    normalized = template.normalize(params or {})
    # Request one extra row so truncation is detected instead of being masked
    # by the SQL LIMIT matching the display row cap.
    sql = template.build_sql(normalized, template.row_limit + 1)
    assert_safe_hogql(sql)
    return ValidatedQuery(
        template=template,
        params=normalized,
        sql=sql,
        params_hash=canonical_params_hash(normalized),
    )


def list_templates() -> list[dict[str, Any]]:
    return [
        {
            "id": template.id,
            "label": template.label,
            "description": template.description,
            "category": template.category,
            "row_limit": template.row_limit,
            "min_cohort_size": template.min_cohort_size,
        }
        for template in TEMPLATES.values()
    ]


def _setting_float(name: str, default: float, *, minimum: float, maximum: float) -> float:
    raw = getattr(settings, name, default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value):
        return default
    return max(minimum, min(maximum, value))


def _setting_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = getattr(settings, name, default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def _timeout_seconds() -> float:
    return _setting_float("POSTHOG_QUERY_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS, minimum=0.01, maximum=60.0)


def _max_response_bytes() -> int:
    return _setting_int(
        "POSTHOG_QUERY_MAX_RESPONSE_BYTES",
        DEFAULT_MAX_RESPONSE_BYTES,
        minimum=128,
        maximum=HARD_MAX_RESPONSE_BYTES,
    )


def _api_host() -> str | None:
    raw = (
        getattr(settings, "POSTHOG_API_HOST", "")
        or getattr(settings, "POSTHOG_HOST", "")
        or "https://us.i.posthog.com"
    )
    try:
        parsed = urlsplit(str(raw).strip())
        port = parsed.port
    except ValueError:
        return None
    # The personal API key is sent as a bearer token: plain HTTP is never allowed.
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return None
    hostname = parsed.hostname.lower()
    # PostHog ingestion hosts (*.i.posthog.com) are not API hosts; derive the
    # matching us/eu API host (*.posthog.com). Explicit hosts stay explicit.
    if hostname.endswith(".i.posthog.com"):
        hostname = hostname[: -len(".i.posthog.com")] + ".posthog.com"
    netloc = f"{hostname}:{port}" if port else hostname
    return f"https://{netloc}"


def posthog_query_target() -> str | None:
    """Return the fixed PostHog query URL for the configured project."""

    project_id = str(getattr(settings, "POSTHOG_PROJECT_ID", "") or "").strip()
    if not _PROJECT_ID_RE.fullmatch(project_id):
        return None
    host = _api_host()
    if host is None:
        return None
    return f"{host}/api/projects/{project_id}/query/"


def posthog_query_configured() -> bool:
    key = str(getattr(settings, "POSTHOG_PERSONAL_API_KEY", "") or "").strip()
    return bool(key and posthog_query_target() is not None)


class AdminHogQLRateLimiter:
    """Per-actor Redis limiter with a bounded in-memory fallback."""

    def __init__(self, *, max_actors: int = 512) -> None:
        self._max_actors = max(1, int(max_actors))
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()

    async def _check_redis(
        self,
        actor_id: str,
        limit: int,
        *,
        bucket_prefix: str = "admin_hogql:rate",
    ) -> tuple[bool, int] | None:
        client = getattr(redis_manager, "redis_client", None)
        if client is None:
            return None
        bucket = int(time.time() // RATE_LIMIT_WINDOW_SECONDS)
        actor_hash = hashlib.sha256(actor_id.encode("utf-8", errors="replace")).hexdigest()[:32]
        key = f"{bucket_prefix}:{actor_hash}:{bucket}"
        try:
            count = await asyncio.wait_for(client.incr(key), timeout=0.5)
            if int(count) == 1:
                await asyncio.wait_for(client.expire(key, RATE_LIMIT_WINDOW_SECONDS + 5), timeout=0.5)
            retry_after = RATE_LIMIT_WINDOW_SECONDS - int(time.time() % RATE_LIMIT_WINDOW_SECONDS)
            return int(count) <= limit, max(1, retry_after)
        except Exception as exc:
            logger.warning(
                "Admin HogQL Redis rate limiter unavailable; using in-memory fallback (%s)",
                type(exc).__name__,
            )
            return None

    def _check_memory(self, actor_id: str, limit: int) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - RATE_LIMIT_WINDOW_SECONDS
        with self._lock:
            bucket = self._buckets.get(actor_id)
            if bucket is None:
                bucket = deque()
                self._buckets[actor_id] = bucket
                while len(self._buckets) > self._max_actors:
                    self._buckets.popitem(last=False)
            else:
                self._buckets.move_to_end(actor_id)
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = max(1, int(math.ceil(bucket[0] + RATE_LIMIT_WINDOW_SECONDS - now)))
                return False, retry_after
            bucket.append(now)
            return True, 0

    async def check(
        self,
        actor_id: str,
        *,
        limit: int | None = None,
        bucket_prefix: str = "admin_hogql:rate",
    ) -> tuple[bool, int]:
        if limit is None:
            limit = _setting_int(
                "ADMIN_HOGQL_RATE_LIMIT_PER_MINUTE",
                DEFAULT_RATE_LIMIT_PER_MINUTE,
                minimum=1,
                maximum=600,
            )
        redis_result = await self._check_redis(actor_id, limit, bucket_prefix=bucket_prefix)
        if redis_result is not None:
            return redis_result
        return self._check_memory(actor_id, limit)


admin_hogql_rate_limiter = AdminHogQLRateLimiter()
admin_hogql_denial_limiter = AdminHogQLRateLimiter(max_actors=2048)


def _clean_string(value: Any, *, max_length: int = 80) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = _CONTROL_RE.sub("", value).strip()
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length]
    return cleaned or None


def _as_count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return None
        return int(value)
    if isinstance(value, str) and value.isdigit() and len(value) <= 18:
        return int(value)
    return None


def _coerce_date(value: Any) -> str | None:
    """Validate ISO calendar dates from upstream aggregate rows."""

    if value is None:
        return None
    if not isinstance(value, str):
        raise HogQLUpstreamError("Unexpected PostHog date value.")
    candidate = value.strip()
    if not _DATE_RE.fullmatch(candidate):
        raise HogQLUpstreamError("Unexpected PostHog date value.")
    try:
        datetime.strptime(candidate, "%Y-%m-%d")
    except ValueError:
        raise HogQLUpstreamError("Unexpected PostHog date value.") from None
    return candidate


def _coerce_flag(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int) and value in (0, 1):
        return value
    if isinstance(value, float) and math.isfinite(value) and value in (0.0, 1.0):
        return int(value)
    if isinstance(value, str) and value in {"0", "1"}:
        return int(value)
    raise HogQLUpstreamError("Unexpected PostHog eligibility value.")


def _coerce_value(column: str, value: Any) -> Any:
    if column in {"day", "cohort_week"}:
        return _coerce_date(value)
    if column in {"week_1_eligible", "week_4_eligible"}:
        return _coerce_flag(value)
    if column in {"step", "event"}:
        return _clean_string(value, max_length=64)
    return _as_count(value)


def _parse_upstream_rows(
    payload: Mapping[str, Any],
    template: HogQLTemplate,
) -> tuple[list[dict[str, Any]], bool]:
    raw_results = payload.get("results")
    if not isinstance(raw_results, list):
        raise HogQLUpstreamError("Unexpected PostHog response shape.")
    raw_columns = payload.get("columns")
    if (
        not isinstance(raw_columns, list)
        or not raw_columns
        or not all(isinstance(item, str) and item for item in raw_columns)
    ):
        raise HogQLUpstreamError("Unexpected PostHog response shape.")
    upstream_columns = [item[:80] for item in raw_columns]
    source_columns = template.upstream_columns or template.columns
    # Never fall back to positional mapping when a column is missing: that
    # would silently put values in the wrong aggregate field.
    if any(column not in upstream_columns for column in source_columns):
        raise HogQLUpstreamError("Unexpected PostHog response shape.")
    index_by_name = {name: idx for idx, name in enumerate(upstream_columns)}
    truncated = len(raw_results) > template.row_limit
    parsed: list[dict[str, Any]] = []
    for raw_row in raw_results[: template.row_limit]:
        row: dict[str, Any] = {}
        if isinstance(raw_row, Mapping):
            if any(column not in raw_row for column in source_columns):
                raise HogQLUpstreamError("Unexpected PostHog response shape.")
            for column in source_columns:
                row[column] = _coerce_value(column, raw_row.get(column))
        elif isinstance(raw_row, (list, tuple)):
            for column in source_columns:
                idx = index_by_name[column]
                if idx >= len(raw_row):
                    raise HogQLUpstreamError("Unexpected PostHog response shape.")
                row[column] = _coerce_value(column, raw_row[idx])
        else:
            raise HogQLUpstreamError("Unexpected PostHog response shape.")
        parsed.append(row)
    return parsed, truncated


def _process_rows(
    template_id: str,
    rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int, int, int, int]:
    """Apply suppression and return (rows, suppressed_rows, suppressed_cells, primary, complementary)."""

    min_size = MIN_COHORT_SIZE
    primary_suppressed_cells = 0
    complementary_suppressed_cells = 0
    if template_id == "activation_funnel":
        source = rows[0] if rows else {}
        visible: list[dict[str, Any]] = []
        suppressed_cells = 0
        for key, label, _event_name in _ACTIVATION_STEPS:
            count = _as_count(source.get(key))
            suppressed = count is not None and 0 < count < min_size
            if suppressed:
                suppressed_cells += 1
                primary_suppressed_cells += 1
            count_status = "suppressed" if suppressed else ("unavailable" if count is None else "ok")
            visible.append(
                {
                    "step": key,
                    "label": label,
                    "count": None if suppressed else count,
                    "suppressed": suppressed,
                    "count_status": count_status,
                }
            )
        return (
            visible,
            0,
            suppressed_cells,
            primary_suppressed_cells,
            complementary_suppressed_cells,
        )

    visible_rows: list[dict[str, Any]] = []
    suppressed_rows = 0
    suppressed_cells = 0
    for row in rows:
        if template_id == "event_trends":
            events = row.get("events")
            users = row.get("users")
            if events is None or users is None or events < min_size or users < min_size:
                suppressed_rows += 1
                continue
            visible_rows.append({"day": row.get("day"), "events": events, "users": users})
        elif template_id == "weekly_retention":
            cohort_users = row.get("cohort_users")
            if cohort_users is None or cohort_users < min_size:
                suppressed_rows += 1
                continue
            cleaned_row: dict[str, Any] = {
                "cohort_week": row.get("cohort_week"),
                "cohort_users": cohort_users,
            }
            for column, eligible_column in (
                ("retained_week_1", "week_1_eligible"),
                ("retained_week_4", "week_4_eligible"),
            ):
                value = row.get(column)
                eligible = row.get(eligible_column)
                status = "ok"
                if eligible == 0:
                    value = None
                    status = "not_yet_eligible"
                elif eligible is None or value is None:
                    value = None
                    status = "unavailable"
                elif 0 < value < min_size:
                    value = None
                    status = "suppressed"
                    suppressed_cells += 1
                    primary_suppressed_cells += 1
                elif 0 <= value <= cohort_users and 0 < cohort_users - value < min_size:
                    # Complementary suppression: a 98-of-100 cell would reveal
                    # the small 2-user remainder, so hide the large cell too.
                    value = None
                    status = "suppressed_complementary"
                    suppressed_cells += 1
                    complementary_suppressed_cells += 1
                cleaned_row[column] = value
                cleaned_row[f"{column}_status"] = status
            week_1 = cleaned_row.get("retained_week_1")
            week_4 = cleaned_row.get("retained_week_4")
            if (
                cleaned_row.get("retained_week_1_status") == "ok"
                and cleaned_row.get("retained_week_4_status") == "ok"
                and isinstance(week_1, int)
                and isinstance(week_4, int)
                and 0 < week_1 - week_4 < min_size
            ):
                # Week-4 returners are a subset of week-1 returners. Showing
                # both cells would reveal a small week-4 drop-off cohort.
                cleaned_row["retained_week_4"] = None
                cleaned_row["retained_week_4_status"] = "suppressed_complementary"
                suppressed_cells += 1
                complementary_suppressed_cells += 1
            visible_rows.append(cleaned_row)
        elif template_id == "replay_health":
            replays = row.get("replays")
            users = row.get("users")
            if replays is None or users is None or replays < min_size or users < min_size:
                suppressed_rows += 1
                continue
            visible_rows.append(
                {
                    "day": row.get("day"),
                    "replays": replays,
                    "users": users,
                    "active_ms": row.get("active_ms"),
                    "console_errors": row.get("console_errors"),
                    "clicks": row.get("clicks"),
                    "keypresses": row.get("keypresses"),
                }
            )
        elif template_id == "replay_errors":
            errors = row.get("errors")
            users = row.get("users")
            if errors is None or users is None or errors < min_size or users < min_size:
                suppressed_rows += 1
                continue
            visible_rows.append({"day": row.get("day"), "errors": errors, "users": users})
        else:  # pragma: no cover - static allowlist guards this
            raise HogQLValidationError("Unknown HogQL template.")
    return (
        visible_rows,
        suppressed_rows,
        suppressed_cells,
        primary_suppressed_cells,
        complementary_suppressed_cells,
    )


async def execute_validated(validated: ValidatedQuery) -> dict[str, Any]:
    """Execute one validated template against PostHog and return safe aggregates."""

    api_key = str(getattr(settings, "POSTHOG_PERSONAL_API_KEY", "") or "").strip()
    target = posthog_query_target()
    if not api_key or target is None:
        raise HogQLNotConfigured()

    timeout = _timeout_seconds()
    max_bytes = _max_response_bytes()
    template = validated.template
    request_payload = {
        "query": {
            "kind": "HogQLQuery",
            "query": validated.sql,
        }
    }

    async def _fetch() -> bytes:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
            async with client.stream(
                "POST",
                target,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                json=request_payload,
            ) as response:
                if response.status_code >= 400:
                    raise HogQLUpstreamError()
                content_length = None
                if response.headers:
                    content_length = response.headers.get("content-length")
                if content_length is not None:
                    try:
                        if int(content_length) > max_bytes:
                            raise HogQLResponseTooLarge()
                    except ValueError:
                        pass
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if not chunk:
                        continue
                    if len(body) + len(chunk) > max_bytes:
                        raise HogQLResponseTooLarge()
                    body.extend(chunk)
                return bytes(body)

    try:
        raw_body = await asyncio.wait_for(_fetch(), timeout=timeout)
    except AdminHogQLError:
        raise
    except (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException) as exc:
        logger.warning("Admin HogQL query timed out (%s)", type(exc).__name__)
        raise HogQLTimeout() from None
    except httpx.HTTPError as exc:
        logger.warning("Admin HogQL transport error (%s)", type(exc).__name__)
        raise HogQLUpstreamError() from None
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.warning("Admin HogQL query failed (%s)", type(exc).__name__)
        raise HogQLUpstreamError() from None

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HogQLUpstreamError() from None
    if not isinstance(payload, Mapping):
        raise HogQLUpstreamError()

    parsed_rows, truncated = _parse_upstream_rows(payload, template)
    (
        visible_rows,
        suppressed_rows,
        suppressed_cells,
        primary_suppressed_cells,
        complementary_suppressed_cells,
    ) = _process_rows(template.id, parsed_rows)
    return {
        "status": "ok",
        "template": template.id,
        "label": template.label,
        "description": template.description,
        "category": template.category,
        "params": validated.params,
        "params_hash": validated.params_hash,
        "columns": list(template.columns),
        "rows": visible_rows,
        "row_count": len(visible_rows),
        "suppressed_count": suppressed_rows + suppressed_cells,
        "suppressed_rows": suppressed_rows,
        "suppressed_cells": suppressed_cells,
        "suppression": {
            "min_cohort_size": template.min_cohort_size,
            "suppressed_rows": suppressed_rows,
            "suppressed_cells": suppressed_cells,
            "primary_suppressed_cells": primary_suppressed_cells,
            "complementary_suppressed_cells": complementary_suppressed_cells,
            "rule": (
                "Counts 1-4 are suppressed. Retention cells whose remainder against "
                "cohort_users is 1-4 are complementary-suppressed."
            ),
        },
        "truncated": truncated,
        "limit": template.row_limit,
        "min_cohort_size": template.min_cohort_size,
        "read_only": True,
        "aggregate_only": True,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
