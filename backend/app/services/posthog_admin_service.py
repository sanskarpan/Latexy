"""Admin-only PostHog surveys and experiments proxy (issue #2167).

The admin browser never supplies a URL, SQL/HogQL statement, project id, or API
key. It selects one of a fixed set of allowlisted operations below; this module
builds the fixed PostHog API URL from server configuration, calls PostHog with a
server-only personal API key, bounds timeout/response size/pagination, projects
responses onto an explicit safe field allowlist, and suppresses small cohorts.

Privacy boundary
----------------
* The personal API key is read only from ``settings``. It is never returned,
  logged, stored in audit rows, or placed in a client-visible error.
* Survey responses are aggregated server-side. Distinct ids, session ids,
  response UUIDs, person properties, URLs, free-text answers, emails and replay
  secrets are never returned. Only counts and numeric score buckets survive,
  and every count of 1-4 is withheld by the five-user rule.
* Text fields copied from PostHog (survey/experiment names, descriptions,
  questions, choices) are bounded, control characters are stripped and
  email/token patterns are redacted.
* Targeted dimensions are limited to the plan-family and registered-feature
  allowlists parsed from PostHog flag filters; raw flag filters and cohort
  definitions are never returned.
* Mutations require explicit confirmation and a reason; the route writes an
  append-only audit row. The sensitive aggregate response read is audited too.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

import httpx

from ..core.config import PLAN_FAMILY_ALIASES, settings
from ..core.feature_registry import PLAN_FAMILIES
from ..core.logging import get_logger
from .analytics_vocabulary import is_allowed_feature_label

logger = get_logger(__name__)

MIN_SAMPLE = 5
MIN_GROUP_SIZE = 5
DEFAULT_LIST_LIMIT = 25
MAX_LIST_LIMIT = 100
MAX_OFFSET = 10_000
# Survey response aggregation is never addressable at small page sizes or
# arbitrary offsets: a page must contain at least five respondents and offsets
# are fixed at zero so an admin cannot drill into an individual response.
RESPONSE_PAGE_SIZE = 50
MIN_RESPONSE_PAGE_SIZE = RESPONSE_PAGE_SIZE
MAX_RESPONSE_PAGE_SIZE = RESPONSE_PAGE_SIZE
MAX_SEARCH_LENGTH = 100
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_RESPONSE_BYTES = 256 * 1024
HARD_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MIN_MAX_RESPONSE_BYTES = 1024

ALLOWED_API_HOSTS = frozenset({"app.posthog.com", "us.posthog.com", "eu.posthog.com"})
HOST_FROM_INGEST_HOST = {
    "app.posthog.com": "app.posthog.com",
    "us.posthog.com": "us.posthog.com",
    "eu.posthog.com": "eu.posthog.com",
    "us.i.posthog.com": "us.posthog.com",
    "eu.i.posthog.com": "eu.posthog.com",
}

_PROJECT_ID_RE = re.compile(r"^[0-9]{1,20}$")
_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}$")
_SEARCH_RE = re.compile(r"^[A-Za-z0-9 _.\-]{0,100}$")
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ][0-9:.+Z-]{1,30})?$")
_EMAIL_RE = re.compile(
    r"\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b", re.IGNORECASE
)
_TOKEN_RE = re.compile(
    r"(?i)(?:phc_|phx_|phx_|sk-|Bearer\s+|ghp_|xox[baprs]-)[A-Za-z0-9._~+/=-]{8,}"
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

SURVEY_STATUSES: tuple[str, ...] = ("draft", "running", "complete", "archived")
SURVEY_TYPES: tuple[str, ...] = (
    "popover",
    "widget",
    "api",
    "external_survey",
)
EXPERIMENT_STATUSES: tuple[str, ...] = (
    "draft",
    "running",
    "paused",
    "stopped",
    "complete",
    "exposure_frozen",
    "archived",
)
EXPERIMENT_TYPES: tuple[str, ...] = ("web", "product")
EXPERIMENT_CONCLUSIONS: tuple[str, ...] = ("won", "lost", "inconclusive")
METRIC_TYPES: tuple[str, ...] = (
    "funnel",
    "mean",
    "ratio",
    "retention",
    "trend",
    "unknown",
)
QUESTION_TYPES: tuple[str, ...] = (
    "open",
    "open_ended",
    "rating",
    "scale",
    "nps",
    "csat",
    "single_choice",
    "multiple_choice",
    "link",
    "unknown",
)
RATING_QUESTION_TYPES = frozenset({"rating", "scale", "nps", "csat"})
EXPERIMENT_PAUSE_ALLOWED_STATES = frozenset({"running"})
EXPERIMENT_END_ALLOWED_STATES = frozenset({"running", "paused"})
SURVEY_PAUSE_ALLOWED_STATES = frozenset({"running"})
SURVEY_STOP_ALLOWED_STATES = frozenset({"running", "complete"})
GUARDRAIL_POLICY: tuple[dict[str, str], ...] = (
    {
        "key": "compile_error_rate",
        "label": "Compile error rate",
        "direction": "down",
        "definition": "Share of subjects with a failed compilation in the outcome horizon.",
    },
    {
        "key": "checkout_abandonment_rate",
        "label": "Checkout abandonment",
        "direction": "down",
        "definition": "Share of checkout intents without a paid subscription or settled payment.",
    },
)


class PostHogAdminError(Exception):
    """Base error with a fixed safe code and bounded message."""

    code = "posthog_admin_error"
    status_code = 502
    default_message = "PostHog admin request failed."

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.default_message)
        self.message = str(self) if message else self.default_message


class PostHogValidationError(PostHogAdminError):
    code = "invalid_request"
    status_code = 422
    default_message = "Invalid PostHog admin request."


class PostHogNotConfigured(PostHogAdminError):
    code = "not_configured"
    status_code = 503
    default_message = "PostHog admin controls are not configured on this server."


class PostHogNotFound(PostHogAdminError):
    code = "not_found"
    status_code = 404
    default_message = "PostHog item not found."


class PostHogInvalidState(PostHogAdminError):
    code = "invalid_state"
    status_code = 409
    default_message = "PostHog item is not in an allowed state for this action."


class PostHogUpstreamError(PostHogAdminError):
    code = "upstream_error"
    status_code = 502
    default_message = "PostHog request failed."


class PostHogTimeout(PostHogAdminError):
    code = "upstream_timeout"
    status_code = 504
    default_message = "PostHog request timed out."


class PostHogResponseTooLarge(PostHogAdminError):
    code = "response_too_large"
    status_code = 502
    default_message = "PostHog response exceeded the allowed size."


@dataclass(frozen=True)
class PostHogAdminConfig:
    api_key: str
    project_id: str
    api_host: str | None
    missing: tuple[str, ...]

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.api_host and self.missing == ())


def _setting_str(name: str) -> str:
    return str(getattr(settings, name, "") or "").strip()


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


def _normalize_api_host(raw: str) -> str | None:
    if not raw:
        return None
    try:
        parsed = urlsplit(raw.strip())
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        return None
    host = parsed.hostname.lower()
    if host not in ALLOWED_API_HOSTS:
        return None
    return f"https://{host}"


def _derive_api_host() -> str | None:
    override = _setting_str("POSTHOG_API_HOST")
    if override:
        return _normalize_api_host(override)
    raw = _setting_str("POSTHOG_HOST") or "https://us.i.posthog.com"
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    if parsed.scheme != "https" or not parsed.hostname:
        return None
    host = HOST_FROM_INGEST_HOST.get(parsed.hostname.lower())
    if not host:
        return None
    return f"https://{host}"


def posthog_wire_target() -> tuple[str, str] | None:
    """Return the validated ``(project_id, https_api_host)`` with no key check."""

    project_id = _setting_str("POSTHOG_PROJECT_ID") or "756020"
    api_host = _derive_api_host()
    if api_host is None or not _PROJECT_ID_RE.fullmatch(project_id):
        return None
    return project_id, api_host


def admin_config() -> PostHogAdminConfig:
    api_key = _setting_str("POSTHOG_PERSONAL_API_KEY")
    project_id = _setting_str("POSTHOG_PROJECT_ID") or "756020"
    api_host = _derive_api_host()
    missing: list[str] = []
    if not api_key:
        missing.append("POSTHOG_PERSONAL_API_KEY")
    if not _PROJECT_ID_RE.fullmatch(project_id):
        missing.append("POSTHOG_PROJECT_ID")
    if api_host is None:
        missing.append("POSTHOG_API_HOST")
    return PostHogAdminConfig(
        api_key=api_key,
        project_id=project_id,
        api_host=api_host,
        missing=tuple(missing),
    )


def posthog_admin_configured() -> bool:
    return admin_config().configured


def admin_status() -> dict[str, Any]:
    """Return safe configuration state. The personal key is never included."""

    cfg = admin_config()
    configured = cfg.configured
    links: dict[str, str] | None = None
    if configured and cfg.api_host:
        base = f"{cfg.api_host}/project/{cfg.project_id}"
        links = {
            "project": base,
            "surveys": f"{base}/surveys",
            "experiments": f"{base}/experiments",
        }
    state: dict[str, Any] = {
        "configured": configured,
        "status": "configured" if configured else "not_configured",
        "personal_api_key_configured": bool(cfg.api_key),
        "project_id_configured": bool(
            cfg.project_id and _PROJECT_ID_RE.fullmatch(cfg.project_id)
        ),
        "project_id": cfg.project_id if _PROJECT_ID_RE.fullmatch(cfg.project_id) else None,
        "api_host": cfg.api_host if cfg.api_host else None,
        "api_host_valid": cfg.api_host is not None,
        "missing": list(cfg.missing),
        "required_env": [
            "POSTHOG_PERSONAL_API_KEY",
            "POSTHOG_PROJECT_ID",
            "POSTHOG_API_HOST",
        ],
        "links": links,
        "minimum_sample": MIN_SAMPLE,
        "guardrail_policy": [dict(item) for item in GUARDRAIL_POLICY],
        "privacy": {
            "aggregate_only": True,
            "free_text_withheld": True,
            "personal_api_key_exposed": False,
            "replay_secrets_exposed": False,
        },
        "generated_at": _now_iso(),
    }
    try:
        from .posthog_embed_service import embed_status_metadata

        embeds = embed_status_metadata()
    except Exception:  # pragma: no cover - defensive metadata boundary
        embeds = {
            "enabled": False,
            "configured": False,
            "dashboard_count": 0,
            "allowlist_valid": False,
            "public_sharing_used": False,
            "iframe_allowed": False,
        }
    state["embeds"] = embeds
    state["embed_configured"] = bool(embeds.get("configured"))
    return state


def _require_config() -> PostHogAdminConfig:
    cfg = admin_config()
    if not cfg.configured or cfg.api_host is None:
        raise PostHogNotConfigured()
    return cfg


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def _timeout_seconds() -> float:
    return _setting_float(
        "POSTHOG_QUERY_TIMEOUT_SECONDS",
        DEFAULT_TIMEOUT_SECONDS,
        minimum=0.5,
        maximum=30.0,
    )


def _max_response_bytes() -> int:
    return _setting_int(
        "POSTHOG_QUERY_MAX_RESPONSE_BYTES",
        DEFAULT_MAX_RESPONSE_BYTES,
        minimum=MIN_MAX_RESPONSE_BYTES,
        maximum=HARD_MAX_RESPONSE_BYTES,
    )


def _safe_id(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    return text if _ITEM_ID_RE.fullmatch(text) else None


def _safe_key(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if _KEY_RE.fullmatch(text) else None


def _clean_text(value: Any, max_length: int = 200) -> str | None:
    if not isinstance(value, str):
        return None
    text = _CONTROL_RE.sub(" ", value)
    text = " ".join(text.split())
    if not text:
        return None
    text = _EMAIL_RE.sub("[redacted]", text)
    text = _TOKEN_RE.sub("[redacted]", text)
    return text[:max_length]


def _safe_iso(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) > 40 or not _ISO_RE.fullmatch(text):
        return None
    return text


def _safe_bool(value: Any) -> bool:
    return value if isinstance(value, bool) else False


def _safe_number(value: Any) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return None


def _validate_reason(value: Any) -> str:
    if not isinstance(value, str):
        raise PostHogValidationError("reason must be text")
    cleaned = " ".join(value.split())
    if len(cleaned) < 3:
        raise PostHogValidationError("reason must be at least 3 characters")
    if len(cleaned) > 1000:
        raise PostHogValidationError("reason must be at most 1000 characters")
    if _CONTROL_RE.search(value):
        raise PostHogValidationError("reason contains invalid control characters")
    return cleaned


def _require_confirm(value: Any) -> None:
    if value is not True:
        raise PostHogValidationError("Explicit confirmation is required")


def _validated_limit_offset(limit: Any, offset: Any) -> tuple[int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise PostHogValidationError("limit must be an integer")
    if isinstance(offset, bool) or not isinstance(offset, int):
        raise PostHogValidationError("offset must be an integer")
    if limit < 1 or limit > MAX_LIST_LIMIT:
        raise PostHogValidationError(
            f"limit must be between 1 and {MAX_LIST_LIMIT}"
        )
    if offset < 0 or offset > MAX_OFFSET:
        raise PostHogValidationError(f"offset must be between 0 and {MAX_OFFSET}")
    return limit, offset


def _validated_search(search: Any) -> str | None:
    if search is None:
        return None
    if not isinstance(search, str):
        raise PostHogValidationError("search must be text")
    cleaned = search.strip()
    if not cleaned:
        return None
    if _EMAIL_RE.search(cleaned):
        raise PostHogValidationError("search must not contain an email address")
    if len(cleaned) > MAX_SEARCH_LENGTH or not _SEARCH_RE.fullmatch(cleaned):
        raise PostHogValidationError(
            "search must be at most 100 letters, digits, spaces, dots, dashes or underscores"
        )
    return cleaned


def _validated_target(
    plan: Any, feature: Any
) -> tuple[str | None, str | None]:
    normalized_plan: str | None = None
    if plan is not None:
        if not isinstance(plan, str):
            raise PostHogValidationError("plan must be text")
        raw = plan.strip().lower()
        if raw:
            if raw not in PLAN_FAMILIES:
                raise PostHogValidationError(
                    "plan must be one of: " + ", ".join(PLAN_FAMILIES)
                )
            normalized_plan = raw
    normalized_feature: str | None = None
    if feature is not None:
        if not isinstance(feature, str):
            raise PostHogValidationError("feature must be text")
        raw = feature.strip()
        if raw:
            if not is_allowed_feature_label(raw):
                raise PostHogValidationError(
                    "feature must be a registered feature key"
                )
            normalized_feature = raw
    return normalized_plan, normalized_feature


async def _posthog_request(
    method: str,
    path: str,
    *,
    params: Mapping[str, Any] | None = None,
    json_body: Mapping[str, Any] | None = None,
    api_key: str | None = None,
) -> Mapping[str, Any]:
    """Call one fixed, internally constructed PostHog API path.

    ``api_key`` is an explicit override for the dedicated privacy key used by
    CDP writes; it is never derived from a caller-supplied value and never falls
    back to the broad admin key.
    """

    if api_key is None:
        cfg = _require_config()
        key = cfg.api_key
        api_host = cfg.api_host
    else:
        key = str(api_key).strip()
        api_host = _derive_api_host()
        if not key or api_host is None:
            raise PostHogNotConfigured()
    if not path.startswith("/api/projects/") or ".." in path or "?" in path or "#" in path:
        # Defense in depth: callers never build paths from request input.
        raise PostHogValidationError("Invalid PostHog API path.")
    url = f"{api_host}{path}"
    timeout = _timeout_seconds()
    max_bytes = _max_response_bytes()
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    async def _fetch() -> bytes:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
        ) as client:
            async with client.stream(
                method.upper(),
                url,
                headers=headers,
                params=dict(params or {}),
                json=json_body,
            ) as response:
                if response.status_code == 404:
                    raise PostHogNotFound()
                # Reject redirects and all non-2xx responses without reading or
                # echoing their bodies.
                if response.status_code >= 300:
                    raise PostHogUpstreamError()
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise PostHogResponseTooLarge()
                    chunks.append(chunk)
                return b"".join(chunks)

    try:
        raw = await asyncio.wait_for(_fetch(), timeout=timeout)
    except PostHogAdminError:
        raise
    except (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException) as exc:
        logger.warning("Admin PostHog request timed out (%s)", type(exc).__name__)
        raise PostHogTimeout() from None
    except httpx.HTTPError as exc:
        logger.warning("Admin PostHog transport error (%s)", type(exc).__name__)
        raise PostHogUpstreamError() from None
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.warning("Admin PostHog request failed (%s)", type(exc).__name__)
        raise PostHogUpstreamError() from None

    if not raw:
        return {}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PostHogUpstreamError() from None
    if not isinstance(payload, Mapping):
        raise PostHogUpstreamError() from None
    return payload


# --------------------------------------------------------------------------- #
#  Projection / normalization                                                #
# --------------------------------------------------------------------------- #

def _iter_property_dicts(
    value: Any, *, depth: int = 0, budget: list[int] | None = None
) -> Sequence[Mapping[str, Any]]:
    if budget is None:
        budget = [400]
    if depth > 7 or budget[0] <= 0:
        return []
    found: list[Mapping[str, Any]] = []
    if isinstance(value, Mapping):
        if "key" in value and "value" in value and isinstance(value.get("key"), str):
            found.append(value)
            budget[0] -= 1
        for item in value.values():
            if budget[0] <= 0:
                break
            if isinstance(item, (Mapping, list, tuple)):
                found.extend(_iter_property_dicts(item, depth=depth + 1, budget=budget))
    elif isinstance(value, (list, tuple)):
        for item in value[:100]:
            if budget[0] <= 0:
                break
            if isinstance(item, (Mapping, list, tuple)):
                found.extend(_iter_property_dicts(item, depth=depth + 1, budget=budget))
    return found


def _property_values(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        candidates = value[:25]
    else:
        candidates = [value]
    values: list[str] = []
    for candidate in candidates:
        if isinstance(candidate, str) and len(candidate) <= 100:
            values.append(candidate.strip())
    return values


def _extract_targeting(filters: Any) -> dict[str, Any]:
    plans: set[str] = set()
    features: set[str] = set()
    for prop in _iter_property_dicts(filters):
        key = str(prop.get("key") or "").strip().lower()
        operator = str(prop.get("operator") or "exact").strip().lower()
        if operator not in {"exact", "exact_case_insensitive", "contains", "icontains", "in"}:
            continue
        values = _property_values(prop.get("value"))
        if key in {"plan", "plan_family", "plan_key"}:
            for value in values:
                normalized = PLAN_FAMILY_ALIASES.get(value.lower())
                if normalized in PLAN_FAMILIES:
                    plans.add(normalized)
        elif key in {"feature", "feature_key", "feature_keys"}:
            for value in values:
                if is_allowed_feature_label(value):
                    features.add(value)
    return {
        "plans": sorted(plans),
        "features": sorted(features),
        "source": "posthog_flag_filters" if (plans or features) else "none",
    }


def _extract_variants(filters: Any) -> list[dict[str, Any]]:
    variants: list[dict[str, Any]] = []
    seen: set[str] = set()

    def walk(value: Any, depth: int = 0) -> None:
        if depth > 5 or len(variants) >= 10:
            return
        if isinstance(value, Mapping):
            multivariate = value.get("multivariate")
            if isinstance(multivariate, Mapping) and isinstance(
                multivariate.get("variants"), list
            ):
                for raw in multivariate["variants"][:10]:
                    if not isinstance(raw, Mapping):
                        continue
                    key = _safe_key(raw.get("key"))
                    if not key or key in seen:
                        continue
                    seen.add(key)
                    rollout = _safe_number(raw.get("rollout_percentage"))
                    variants.append(
                        {
                            "key": key[:80],
                            "name": _clean_text(raw.get("name"), 80),
                            "rollout_percentage": (
                                float(rollout)
                                if rollout is not None and 0 <= float(rollout) <= 100
                                else None
                            ),
                        }
                    )
            for key, item in value.items():
                if key == "multivariate":
                    continue
                if isinstance(item, (Mapping, list, tuple)):
                    walk(item, depth + 1)
        elif isinstance(value, (list, tuple)):
            for item in value[:40]:
                if isinstance(item, (Mapping, list, tuple)):
                    walk(item, depth + 1)

    walk(filters)
    return variants


def _extract_flag_key(source: Mapping[str, Any]) -> str | None:
    for candidate in (
        source.get("linked_flag"),
        source.get("targeting_flag"),
        source.get("feature_flag"),
    ):
        if isinstance(candidate, Mapping):
            key = _safe_key(candidate.get("key"))
            if key:
                return key
    for key_name in ("feature_flag_key", "linked_flag_key", "targeting_flag_key"):
        key = _safe_key(source.get(key_name))
        if key:
            return key
    return None


def _normalize_question(raw: Any, index: int) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    question_id = _safe_key(raw.get("id")) or _safe_key(raw.get("question_id"))
    if not question_id:
        question_id = f"q{index + 1}"
    raw_type = str(raw.get("type") or "unknown").strip().lower()
    question_type = raw_type if raw_type in QUESTION_TYPES else "unknown"
    choices: list[dict[str, Any]] = []
    raw_choices = raw.get("choices")
    if isinstance(raw_choices, list):
        for choice_index, choice in enumerate(raw_choices[:20]):
            label = _clean_text(
                choice if isinstance(choice, str) else choice.get("label") if isinstance(choice, Mapping) else None,
                120,
            )
            if label:
                choices.append({"index": choice_index, "label": label})
    return {
        "id": question_id[:80],
        "type": question_type,
        "question": _clean_text(raw.get("question") or raw.get("text"), 400),
        "description": _clean_text(raw.get("description"), 300),
        "choices": choices,
        "required": _safe_bool(raw.get("required")),
    }


def _survey_status(source: Mapping[str, Any], now: datetime) -> str:
    if _safe_bool(source.get("archived")):
        return "archived"
    start = _safe_iso(source.get("start_date"))
    end = _safe_iso(source.get("end_date"))
    if end:
        try:
            parsed_end = datetime.fromisoformat(end.replace("Z", "+00:00"))
            if parsed_end.tzinfo is None:
                parsed_end = parsed_end.replace(tzinfo=timezone.utc)
            if parsed_end <= now:
                return "complete"
        except ValueError:
            pass
    if start:
        return "running"
    return "draft"


def _normalize_survey(raw: Mapping[str, Any], cfg: PostHogAdminConfig) -> dict[str, Any]:
    survey_id = _safe_id(raw.get("id"))
    now = _now()
    raw_type = str(raw.get("type") or "unknown").strip().lower()
    survey_type = raw_type if raw_type in SURVEY_TYPES else "unknown"
    questions_raw = raw.get("questions")
    questions: list[dict[str, Any]] = []
    if isinstance(questions_raw, list):
        for index, item in enumerate(questions_raw[:50]):
            normalized = _normalize_question(item, index)
            if normalized:
                questions.append(normalized)
    linked = raw.get("linked_flag") if isinstance(raw.get("linked_flag"), Mapping) else {}
    targeting = raw.get("targeting_flag") if isinstance(raw.get("targeting_flag"), Mapping) else {}
    linked_filters = linked.get("filters") if isinstance(linked, Mapping) else None
    targeting_filters = targeting.get("filters") if isinstance(targeting, Mapping) else None
    selected_filters = targeting_filters or linked_filters
    targeting_info = _extract_targeting(selected_filters)
    if targeting_info["source"] == "none" and linked_filters is not targeting_filters:
        targeting_info = _extract_targeting(linked_filters)
    return {
        "id": survey_id,
        "name": _clean_text(raw.get("name"), 160) or "Untitled survey",
        "description": _clean_text(raw.get("description"), 600),
        "type": survey_type,
        "status": _survey_status(raw, now),
        "archived": _safe_bool(raw.get("archived")),
        "start_date": _safe_iso(raw.get("start_date")),
        "end_date": _safe_iso(raw.get("end_date")),
        "created_at": _safe_iso(raw.get("created_at")),
        "linked_flag_key": _extract_flag_key(raw),
        "targeting": targeting_info,
        "questions": questions,
        "question_count": len(questions),
        "posthog_url": (
            f"{cfg.api_host}/project/{cfg.project_id}/surveys/{survey_id}"
            if cfg.api_host and cfg.project_id and survey_id
            else None
        ),
    }


def _normalize_metric(raw: Any, index: int, role: str) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    metric_type = str(raw.get("metric_type") or "unknown").strip().lower()
    if metric_type not in METRIC_TYPES:
        metric_type = "unknown"
    name = _clean_text(raw.get("name") or raw.get("custom_name"), 120)
    if not name:
        name = f"{role}_metric_{index + 1}"
    return {"name": name, "metric_type": metric_type, "role": role}


def _normalize_experiment(
    raw: Mapping[str, Any], cfg: PostHogAdminConfig
) -> dict[str, Any]:
    experiment_id = _safe_id(raw.get("id"))
    status_raw = str(raw.get("status") or "").strip().lower()
    if status_raw == "complete":
        status_raw = "stopped"
    feature_flag = raw.get("feature_flag") if isinstance(raw.get("feature_flag"), Mapping) else {}
    # PostHog exposes "paused" as a virtual state: the stored status stays
    # ``running`` while the linked feature flag is inactive.
    if status_raw == "running" and feature_flag.get("active") is False:
        status_raw = "paused"
    if status_raw not in EXPERIMENT_STATUSES:
        status_raw = "unknown"
    raw_type = str(raw.get("type") or "unknown").strip().lower()
    experiment_type = raw_type if raw_type in EXPERIMENT_TYPES else "unknown"
    conclusion_raw = raw.get("conclusion")
    conclusion = (
        conclusion_raw
        if isinstance(conclusion_raw, str)
        and conclusion_raw.strip().lower() in EXPERIMENT_CONCLUSIONS
        else None
    )
    filters = feature_flag.get("filters") if isinstance(feature_flag, Mapping) else None
    if filters is None and isinstance(raw.get("filters"), Mapping):
        filters = raw.get("filters")
    targeting = _extract_targeting(filters)
    variants = _extract_variants(filters)
    metrics: list[dict[str, Any]] = []
    for index, item in enumerate(
        raw.get("metrics") if isinstance(raw.get("metrics"), list) else []
    ):
        if len(metrics) >= 10:
            break
        normalized = _normalize_metric(item, index, "primary")
        if normalized:
            metrics.append(normalized)
    secondary_metrics: list[dict[str, Any]] = []
    secondary_source = raw.get("metrics_secondary")
    if not isinstance(secondary_source, list):
        secondary_source = raw.get("secondary_metrics")
    for index, item in enumerate(
        secondary_source if isinstance(secondary_source, list) else []
    ):
        if len(secondary_metrics) >= 10:
            break
        normalized = _normalize_metric(item, index, "secondary")
        if normalized:
            secondary_metrics.append(normalized)
    return {
        "id": experiment_id,
        "name": _clean_text(raw.get("name"), 160) or "Untitled experiment",
        "description": _clean_text(raw.get("description"), 600),
        "status": status_raw,
        "type": experiment_type,
        "archived": _safe_bool(raw.get("archived")),
        "start_date": _safe_iso(raw.get("start_date")),
        "end_date": _safe_iso(raw.get("end_date")),
        "created_at": _safe_iso(raw.get("created_at")),
        "updated_at": _safe_iso(raw.get("updated_at")),
        "feature_flag_key": _extract_flag_key(raw),
        "targeting": targeting,
        "variants": variants,
        "metrics": metrics,
        "secondary_metrics": secondary_metrics,
        "guardrails": [metric["name"] for metric in secondary_metrics],
        "conclusion": conclusion,
        "posthog_url": (
            f"{cfg.api_host}/project/{cfg.project_id}/experiments/{experiment_id}"
            if cfg.api_host and cfg.project_id and experiment_id
            else None
        ),
    }


def _catalog() -> dict[str, Any]:
    return {
        "plan_families": list(PLAN_FAMILIES),
        "guardrail_policy": [dict(item) for item in GUARDRAIL_POLICY],
        "minimum_sample": MIN_SAMPLE,
        "minimum_group_size": MIN_GROUP_SIZE,
        "pagination": {
            "default_limit": DEFAULT_LIST_LIMIT,
            "max_limit": MAX_LIST_LIMIT,
            "max_offset": MAX_OFFSET,
        },
        "privacy": {
            "aggregate_only": True,
            "free_text_withheld": True,
            "personal_api_key_exposed": False,
            "replay_secrets_exposed": False,
            "pii_fields_accepted": [],
        },
    }


def _page_payload(
    *,
    upstream: Mapping[str, Any],
    items_key: str,
    items: list[dict[str, Any]],
    limit: int,
    offset: int,
    filtered_out: int,
    filters: Mapping[str, Any],
) -> dict[str, Any]:
    upstream_results = upstream.get("results")
    raw_len = len(upstream_results) if isinstance(upstream_results, list) else len(items)
    upstream_count = upstream.get("count")
    if isinstance(upstream_count, bool) or not isinstance(upstream_count, int):
        upstream_count = None
    has_more = bool(upstream.get("next"))
    if not has_more and upstream_count is not None:
        has_more = offset + raw_len < upstream_count
    next_offset = offset + raw_len if has_more and raw_len > 0 else None
    return {
        items_key: items,
        "count": len(items),
        "upstream_count": upstream_count,
        "filtered_out": filtered_out,
        "limit": limit,
        "offset": offset,
        "has_more": has_more,
        "next_offset": next_offset,
        "filters": dict(filters),
        "catalog": _catalog(),
        "generated_at": _now_iso(),
    }


def _matches_targeting(
    item: Mapping[str, Any], plan: str | None, feature: str | None
) -> bool:
    targeting = item.get("targeting")
    if not isinstance(targeting, Mapping):
        return not plan and not feature
    plans = targeting.get("plans") if isinstance(targeting.get("plans"), list) else []
    features = (
        targeting.get("features") if isinstance(targeting.get("features"), list) else []
    )
    if plan and plan not in plans:
        return False
    if feature and feature not in features:
        return False
    return True


async def list_surveys(
    *,
    limit: Any = DEFAULT_LIST_LIMIT,
    offset: Any = 0,
    status: Any = None,
    search: Any = None,
    plan: Any = None,
    feature: Any = None,
) -> dict[str, Any]:
    limit, offset = _validated_limit_offset(limit, offset)
    search_value = _validated_search(search)
    plan_value, feature_value = _validated_target(plan, feature)
    status_value: str | None = None
    if status is not None:
        if not isinstance(status, str) or status.strip().lower() not in {
            "draft",
            "running",
            "complete",
        }:
            raise PostHogValidationError(
                "status must be one of: draft, running, complete"
            )
        status_value = status.strip().lower()
    cfg = _require_config()
    params: dict[str, Any] = {"limit": limit, "offset": offset}
    if status_value:
        params["status"] = status_value
    if search_value:
        params["search"] = search_value
    upstream = await _posthog_request(
        "GET", f"/api/projects/{cfg.project_id}/surveys/", params=params
    )
    results = upstream.get("results")
    if not isinstance(results, list):
        results = []
    normalized = [
        item
        for raw in results[:MAX_LIST_LIMIT]
        if isinstance(raw, Mapping)
        for item in [_normalize_survey(raw, cfg)]
        if item["id"]
    ]
    filtered = [
        item
        for item in normalized
        if _matches_targeting(item, plan_value, feature_value)
    ]
    return _page_payload(
        upstream=upstream,
        items_key="surveys",
        items=filtered,
        limit=limit,
        offset=offset,
        filtered_out=len(normalized) - len(filtered),
        filters={
            "status": status_value,
            "search": search_value,
            "plan": plan_value,
            "feature": feature_value,
        },
    )


async def get_survey(survey_id: Any) -> dict[str, Any]:
    safe_id = _safe_id(survey_id)
    if not safe_id:
        raise PostHogValidationError("Invalid survey id.")
    cfg = _require_config()
    upstream = await _posthog_request(
        "GET", f"/api/projects/{cfg.project_id}/surveys/{safe_id}/"
    )
    normalized = _normalize_survey(upstream, cfg)
    if not normalized["id"]:
        normalized["id"] = safe_id
    return normalized


def _suppressed_count(value: int) -> tuple[int | None, bool]:
    if 0 < value < MIN_SAMPLE:
        return None, True
    return value, False


_RATING_STRING_RE = re.compile(r"^(?:10(?:\.0{1,2})?|[0-9](?:\.[0-9]{1,2})?)$")


def _validated_response_page(limit: Any, offset: Any) -> tuple[int, int]:
    """Only fixed-size first pages are allowed for response aggregation."""

    if isinstance(limit, bool) or not isinstance(limit, int):
        raise PostHogValidationError("limit must be an integer")
    if isinstance(offset, bool) or not isinstance(offset, int):
        raise PostHogValidationError("offset must be an integer")
    if limit != RESPONSE_PAGE_SIZE:
        raise PostHogValidationError(
            f"limit must be exactly {RESPONSE_PAGE_SIZE}; response aggregation does not allow variable page sizes"
        )
    if offset != 0:
        raise PostHogValidationError(
            "offset must be 0; aggregate responses cannot be individually paged"
        )
    return RESPONSE_PAGE_SIZE, 0


def _format_rating_bucket(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _parse_rating_value(value: Any) -> str | None:
    """Parse a bounded 0-10 numeric value or numeric string for rating types."""

    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 5 or not _RATING_STRING_RE.fullmatch(text):
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number) or number < 0 or number > 10:
        return None
    return _format_rating_bucket(number)


def _respondent_key(row: Mapping[str, Any], index: int) -> str:
    for field in ("distinct_id", "session_id", "uuid"):
        value = row.get(field)
        if isinstance(value, str) and value.strip():
            return f"{field}:{value.strip()[:200]}"
    return f"row:{index}"


async def survey_responses_summary(
    survey_id: Any,
    *,
    limit: Any = 50,
    offset: Any = 0,
) -> dict[str, Any]:
    """Aggregate survey answers without returning row-level or small cohorts."""

    safe_id = _safe_id(survey_id)
    if not safe_id:
        raise PostHogValidationError("Invalid survey id.")
    limit_value, offset_value = _validated_response_page(limit, offset)
    cfg = _require_config()
    upstream = await _posthog_request(
        "GET",
        f"/api/projects/{cfg.project_id}/surveys/{safe_id}/responses/",
        params={
            "limit": limit_value,
            "offset": 0,
            "exclude_archived": "true",
        },
    )
    results = upstream.get("results")
    if not isinstance(results, list):
        results = []
    results = results[:limit_value]

    respondent_keys: set[str] = set()
    questions: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(results):
        if not isinstance(row, Mapping):
            continue
        respondent = _respondent_key(row, index)
        respondent_keys.add(respondent)
        answers = row.get("answers")
        if not isinstance(answers, list):
            continue
        for raw_answer in answers[:50]:
            if not isinstance(raw_answer, Mapping):
                continue
            question_id = _safe_key(raw_answer.get("question_id"))
            if not question_id:
                continue
            raw_type = str(raw_answer.get("question_type") or "unknown").strip().lower()
            question_type = raw_type if raw_type in QUESTION_TYPES else "unknown"
            entry = questions.setdefault(
                question_id,
                {
                    "question_type": question_type,
                    "answered": set(),
                    "numeric": set(),
                    "boolean": set(),
                    "text": set(),
                    "score_buckets": {},
                },
            )
            if entry["question_type"] in {"unknown", "open_ended"} and question_type not in {
                "unknown",
                "open_ended",
            }:
                entry["question_type"] = question_type
            entry["answered"].add(respondent)
            answer = raw_answer.get("answer")
            values = answer if isinstance(answer, list) else [answer]
            is_rating = entry["question_type"] in RATING_QUESTION_TYPES
            for value in values[:20]:
                if isinstance(value, bool):
                    entry["boolean"].add(respondent)
                    continue
                if is_rating:
                    bucket = _parse_rating_value(value)
                    if bucket is not None:
                        entry["numeric"].add(respondent)
                        entry["score_buckets"].setdefault(bucket, set()).add(respondent)
                    else:
                        entry["text"].add(respondent)
                elif isinstance(value, (int, float)) and not isinstance(value, bool):
                    if math.isfinite(float(value)):
                        entry["numeric"].add(respondent)
                    else:
                        entry["text"].add(respondent)
                elif isinstance(value, str):
                    entry["text"].add(respondent)
                elif value is not None:
                    entry["text"].add(respondent)

    respondents = len(respondent_keys)
    respondents_visible, respondents_suppressed = _suppressed_count(respondents)
    returned_visible, returned_suppressed = _suppressed_count(len(results))
    page_suppressed = respondents_suppressed

    normalized_questions: list[dict[str, Any]] = []
    suppressed_questions = 0
    if not page_suppressed:
        for qid, entry in sorted(questions.items()):
            answered_count = len(entry["answered"])
            if 0 < answered_count < MIN_SAMPLE:
                suppressed_questions += 1
                continue
            if answered_count == 0:
                continue
            numeric_visible, numeric_suppressed = _suppressed_count(len(entry["numeric"]))
            boolean_visible, boolean_suppressed = _suppressed_count(len(entry["boolean"]))
            text_visible, text_suppressed = _suppressed_count(len(entry["text"]))

            raw_buckets = {
                key: len(subjects)
                for key, subjects in entry["score_buckets"].items()
            }
            any_bucket_suppressed = any(
                0 < count < MIN_SAMPLE for count in raw_buckets.values()
            )
            if any_bucket_suppressed:
                # Drop every bucket key when any bucket is small enough to risk
                # identifying respondents; exact key names must not survive.
                score_counts: dict[str, int] = {}
                score_counts_suppressed = True
            else:
                score_counts = {
                    key: count
                    for key, count in sorted(raw_buckets.items())
                    if count >= MIN_SAMPLE
                }
                score_counts_suppressed = False

            normalized_questions.append(
                {
                    "question_id": qid,
                    "question_type": entry["question_type"],
                    "answered": answered_count,
                    "answered_suppressed": False,
                    "numeric_answers": numeric_visible,
                    "numeric_answers_suppressed": numeric_suppressed,
                    "boolean_answers": boolean_visible,
                    "boolean_answers_suppressed": boolean_suppressed,
                    "text_answers_withheld": text_visible,
                    "text_answers_withheld_suppressed": text_suppressed,
                    "score_counts": score_counts,
                    "score_counts_suppressed": score_counts_suppressed,
                }
            )

    suppressed_questions_visible, suppressed_questions_suppressed = _suppressed_count(
        suppressed_questions
    )
    if page_suppressed:
        text_total_visible = None
        text_total_suppressed = True
    else:
        # Only sum values that were actually returned; never include a
        # suppressed/hidden question in the page-level free-text total.
        shown_text_totals = [
            int(item["text_answers_withheld"])
            for item in normalized_questions
            if item["text_answers_withheld"] is not None
        ]
        text_total_visible = sum(shown_text_totals)
        text_total_suppressed = any(
            bool(item["text_answers_withheld_suppressed"])
            for item in normalized_questions
        )
    return {
        "mode": "aggregate_only",
        "survey_id": safe_id,
        "limit": limit_value,
        "offset": offset_value,
        "returned": returned_visible,
        "returned_suppressed": returned_suppressed,
        "respondents": respondents_visible,
        "respondents_suppressed": respondents_suppressed,
        "page_suppressed": page_suppressed,
        "has_more": bool(upstream.get("has_more") or upstream.get("next")),
        "questions": normalized_questions,
        "suppressed_questions": (
            suppressed_questions_visible if not page_suppressed else None
        ),
        "suppressed_questions_suppressed": (
            suppressed_questions_suppressed if not page_suppressed else False
        ),
        "text_answers_withheld": text_total_visible,
        "text_answers_withheld_suppressed": text_total_suppressed,
        "free_text_withheld": True,
        "row_level_fields_withheld": [
            "distinct_id",
            "session_id",
            "uuid",
            "extra",
            "questions",
        ],
        "generated_at": _now_iso(),
    }

async def list_experiments(
    *,
    limit: Any = DEFAULT_LIST_LIMIT,
    offset: Any = 0,
    status: Any = None,
    search: Any = None,
    plan: Any = None,
    feature: Any = None,
) -> dict[str, Any]:
    limit, offset = _validated_limit_offset(limit, offset)
    search_value = _validated_search(search)
    plan_value, feature_value = _validated_target(plan, feature)
    status_value: str | None = None
    if status is not None:
        if not isinstance(status, str):
            raise PostHogValidationError("status must be text")
        raw_status = status.strip().lower()
        if raw_status != "all":
            if raw_status not in EXPERIMENT_STATUSES:
                raise PostHogValidationError(
                    "status must be one of: all, "
                    + ", ".join(EXPERIMENT_STATUSES)
                )
            status_value = raw_status
    cfg = _require_config()
    params: dict[str, Any] = {"limit": limit, "offset": offset}
    if status_value:
        params["status"] = status_value
    if search_value:
        params["search"] = search_value
    upstream = await _posthog_request(
        "GET", f"/api/projects/{cfg.project_id}/experiments/", params=params
    )
    results = upstream.get("results")
    if not isinstance(results, list):
        results = []
    normalized = [
        item
        for raw in results[:MAX_LIST_LIMIT]
        if isinstance(raw, Mapping)
        for item in [_normalize_experiment(raw, cfg)]
        if item["id"]
    ]
    filtered = [
        item
        for item in normalized
        if _matches_targeting(item, plan_value, feature_value)
    ]
    return _page_payload(
        upstream=upstream,
        items_key="experiments",
        items=filtered,
        limit=limit,
        offset=offset,
        filtered_out=len(normalized) - len(filtered),
        filters={
            "status": status_value,
            "search": search_value,
            "plan": plan_value,
            "feature": feature_value,
        },
    )


async def get_experiment(experiment_id: Any) -> dict[str, Any]:
    safe_id = _safe_id(experiment_id)
    if not safe_id:
        raise PostHogValidationError("Invalid experiment id.")
    cfg = _require_config()
    upstream = await _posthog_request(
        "GET", f"/api/projects/{cfg.project_id}/experiments/{safe_id}/"
    )
    normalized = _normalize_experiment(upstream, cfg)
    if not normalized["id"]:
        normalized["id"] = safe_id
    return normalized


async def _mutation_result(
    *, kind: str, action: str, raw: Mapping[str, Any], cfg: PostHogAdminConfig
) -> dict[str, Any]:
    if kind == "survey":
        item = _normalize_survey(raw, cfg)
    else:
        item = _normalize_experiment(raw, cfg)
    return {"item_type": kind, "action": action, "item": item}


def _require_allowed_state(
    kind: str, item: Mapping[str, Any], allowed: frozenset[str], action: str
) -> None:
    status = str(item.get("status") or "unknown")
    if status not in allowed:
        allowed_text = ", ".join(sorted(allowed))
        raise PostHogInvalidState(
            f"Cannot {action} {kind} while status is {status}; allowed: {allowed_text}."
        )


async def _get_survey_raw(safe_id: str, cfg: PostHogAdminConfig) -> Mapping[str, Any]:
    return await _posthog_request(
        "GET", f"/api/projects/{cfg.project_id}/surveys/{safe_id}/"
    )


async def _get_experiment_raw(safe_id: str, cfg: PostHogAdminConfig) -> Mapping[str, Any]:
    return await _posthog_request(
        "GET", f"/api/projects/{cfg.project_id}/experiments/{safe_id}/"
    )


async def _mutation_response(
    *,
    kind: str,
    action: str,
    safe_id: str,
    cfg: PostHogAdminConfig,
    upstream: Mapping[str, Any],
    refetch: Any,
) -> dict[str, Any]:
    result = await _mutation_result(kind=kind, action=action, raw=upstream, cfg=cfg)
    if not result["item"].get("id"):
        fresh = await refetch()
        result = await _mutation_result(kind=kind, action=action, raw=fresh, cfg=cfg)
    if not result["item"].get("id"):
        result["item"]["id"] = safe_id
    return result


async def pause_survey(
    survey_id: Any, *, reason: Any, confirm: Any
) -> dict[str, Any]:
    safe_id = _safe_id(survey_id)
    if not safe_id:
        raise PostHogValidationError("Invalid survey id.")
    _require_confirm(confirm)
    _validate_reason(reason)
    cfg = _require_config()
    before = _normalize_survey(await _get_survey_raw(safe_id, cfg), cfg)
    _require_allowed_state(
        "survey", before, SURVEY_PAUSE_ALLOWED_STATES, "pause"
    )
    # PostHog surveys have no separate pause endpoint. The lifecycle ``stop/``
    # endpoint sets end_date safely (preserving an existing end_date instead of
    # overwriting history like a raw PATCH would).
    upstream = await _posthog_request(
        "POST",
        f"/api/projects/{cfg.project_id}/surveys/{safe_id}/stop/",
        json_body=None,
    )
    return await _mutation_response(
        kind="survey",
        action="paused",
        safe_id=safe_id,
        cfg=cfg,
        upstream=upstream,
        refetch=lambda: _get_survey_raw(safe_id, cfg),
    )


async def stop_survey(
    survey_id: Any, *, reason: Any, confirm: Any
) -> dict[str, Any]:
    safe_id = _safe_id(survey_id)
    if not safe_id:
        raise PostHogValidationError("Invalid survey id.")
    _require_confirm(confirm)
    _validate_reason(reason)
    cfg = _require_config()
    before = _normalize_survey(await _get_survey_raw(safe_id, cfg), cfg)
    _require_allowed_state(
        "survey", before, SURVEY_STOP_ALLOWED_STATES, "stop"
    )
    upstream = await _posthog_request(
        "POST",
        f"/api/projects/{cfg.project_id}/surveys/{safe_id}/stop/",
        json_body=None,
    )
    return await _mutation_response(
        kind="survey",
        action="stopped",
        safe_id=safe_id,
        cfg=cfg,
        upstream=upstream,
        refetch=lambda: _get_survey_raw(safe_id, cfg),
    )


async def pause_experiment(
    experiment_id: Any, *, reason: Any, confirm: Any
) -> dict[str, Any]:
    safe_id = _safe_id(experiment_id)
    if not safe_id:
        raise PostHogValidationError("Invalid experiment id.")
    _require_confirm(confirm)
    _validate_reason(reason)
    cfg = _require_config()
    before = _normalize_experiment(await _get_experiment_raw(safe_id, cfg), cfg)
    _require_allowed_state(
        "experiment", before, EXPERIMENT_PAUSE_ALLOWED_STATES, "pause"
    )
    # Deactivates the linked feature flag through PostHog's pause endpoint;
    # PATCHing end_date would leave the flag live and destroy date history.
    upstream = await _posthog_request(
        "POST",
        f"/api/projects/{cfg.project_id}/experiments/{safe_id}/pause/",
        json_body=None,
    )
    return await _mutation_response(
        kind="experiment",
        action="paused",
        safe_id=safe_id,
        cfg=cfg,
        upstream=upstream,
        refetch=lambda: _get_experiment_raw(safe_id, cfg),
    )


async def stop_experiment(
    experiment_id: Any, *, reason: Any, confirm: Any
) -> dict[str, Any]:
    safe_id = _safe_id(experiment_id)
    if not safe_id:
        raise PostHogValidationError("Invalid experiment id.")
    _require_confirm(confirm)
    _validate_reason(reason)
    cfg = _require_config()
    before = _normalize_experiment(await _get_experiment_raw(safe_id, cfg), cfg)
    _require_allowed_state(
        "experiment", before, EXPERIMENT_END_ALLOWED_STATES, "stop"
    )
    upstream = await _posthog_request(
        "POST",
        f"/api/projects/{cfg.project_id}/experiments/{safe_id}/end/",
        json_body=None,
    )
    return await _mutation_response(
        kind="experiment",
        action="stopped",
        safe_id=safe_id,
        cfg=cfg,
        upstream=upstream,
        refetch=lambda: _get_experiment_raw(safe_id, cfg),
    )
