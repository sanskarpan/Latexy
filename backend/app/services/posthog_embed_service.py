"""Native, admin-only PostHog dashboard projections (#2171).

PostHog's public sharing / embed URLs are bearer capabilities and are forbidden
by the analytics privacy guardrail. This service therefore never accepts a
share/embed URL or token. Instead it parses a bounded server-only JSON
allowlist of dashboard ids, fetches each dashboard through the existing
server-side PostHog admin API helper, and projects only safe metadata and
insight descriptors. The browser renders native panels and links out to the
authenticated PostHog project; no iframe or public token is used.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping
from urllib.parse import urlsplit

from ..core.config import settings
from . import posthog_admin_service as admin

MAX_CONFIG_BYTES = 16 * 1024
MAX_DASHBOARDS = 20
MAX_INSIGHTS_PER_DASHBOARD = 50

_KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,48}$")
_DASHBOARD_ID_RE = re.compile(r"^[0-9]{1,20}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_URL_RE = re.compile(r"(?i)(?:https?://|ftp://|www\.)")
_TOKEN_RE = re.compile(
    r"(?i)(?:(?:phc_|phx_|sk-|ghp_|xox[baprs]-)[A-Za-z0-9._~+/=-]{6,}|"
    r"bearer\s+[A-Za-z0-9._~+/=-]{8,}|api[_-]?key\s*[:=])"
)
_INSIGHT_TYPE_VALUES = frozenset(
    {
        "trends",
        "funnels",
        "retention",
        "paths",
        "stickiness",
        "lifecycle",
        "table",
        "pie",
        "bar",
        "line",
        "number",
        "bold_number",
        "world_map",
        "histogram",
        "sparkline",
        "unknown",
    }
)
_INSIGHT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class EmbedConfigError(ValueError):
    """Safe, bounded allowlist validation error."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class EmbedDashboard:
    key: str
    dashboard_id: str
    label: str
    description: str


@dataclass(frozen=True)
class EmbedConfig:
    enabled: bool
    dashboards: tuple[EmbedDashboard, ...]
    valid: bool
    error: str | None
    missing: tuple[str, ...]

    @property
    def allowlist_configured(self) -> bool:
        return self.valid and bool(self.dashboards)

    @property
    def configured(self) -> bool:
        return self.enabled and self.allowlist_configured and admin.admin_config().configured


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_text(value: Any, *, max_length: int, required: bool = False) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise EmbedConfigError("invalid_text")
    if _CONTROL_RE.search(value):
        raise EmbedConfigError("control_char")
    text = " ".join(value.split())
    if required and not text:
        raise EmbedConfigError("empty_text")
    if len(text) > max_length:
        raise EmbedConfigError("text_too_long")
    if _URL_RE.search(text) or _TOKEN_RE.search(text):
        raise EmbedConfigError("unsafe_text")
    return text


def parse_embed_allowlist(raw: Any) -> tuple[EmbedDashboard, ...]:
    """Parse and strictly validate the bounded JSON dashboard allowlist."""

    if raw is None:
        return ()
    if not isinstance(raw, str):
        raise EmbedConfigError("invalid_config")
    text = raw.strip()
    if not text:
        return ()
    if len(text.encode("utf-8")) > MAX_CONFIG_BYTES:
        raise EmbedConfigError("config_too_large")
    if _CONTROL_RE.search(text):
        raise EmbedConfigError("control_char")
    if _URL_RE.search(text) or re.search(r"(?i)(?:phc_|phx_|bearer\s)", text):
        raise EmbedConfigError("unsafe_config")
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        raise EmbedConfigError("invalid_json") from None
    if not isinstance(parsed, list):
        raise EmbedConfigError("config_must_be_list")
    if len(parsed) > MAX_DASHBOARDS:
        raise EmbedConfigError("too_many_dashboards")
    entries: list[EmbedDashboard] = []
    seen_keys: set[str] = set()
    seen_ids: set[str] = set()
    for item in parsed:
        if not isinstance(item, Mapping):
            raise EmbedConfigError("invalid_entry")
        if set(item) - {"key", "dashboard_id", "label", "description"}:
            raise EmbedConfigError("unexpected_field")
        key = item.get("key")
        if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
            raise EmbedConfigError("invalid_key")
        if key in seen_keys:
            raise EmbedConfigError("duplicate_key")
        dashboard_id = item.get("dashboard_id")
        if not isinstance(dashboard_id, str) or not _DASHBOARD_ID_RE.fullmatch(dashboard_id):
            raise EmbedConfigError("invalid_dashboard_id")
        if dashboard_id in seen_ids:
            raise EmbedConfigError("duplicate_dashboard_id")
        label = _safe_text(item.get("label"), max_length=80, required=True)
        description = _safe_text(item.get("description"), max_length=240, required=False)
        seen_keys.add(key)
        seen_ids.add(dashboard_id)
        entries.append(
            EmbedDashboard(
                key=key,
                dashboard_id=dashboard_id,
                label=label,
                description=description,
            )
        )
    return tuple(entries)


def embed_config() -> EmbedConfig:
    enabled = bool(getattr(settings, "POSTHOG_EMBED_ENABLED", False))
    raw = getattr(settings, "POSTHOG_EMBED_DASHBOARDS", "")
    try:
        dashboards = parse_embed_allowlist(raw)
        valid = True
        error: str | None = None
    except EmbedConfigError as exc:
        dashboards = ()
        valid = False
        error = exc.code
    missing: list[str] = []
    if not enabled:
        missing.append("POSTHOG_EMBED_ENABLED")
    if not valid or not dashboards:
        missing.append("POSTHOG_EMBED_DASHBOARDS")
    admin_cfg = admin.admin_config()
    if not admin_cfg.configured:
        missing.extend(admin_cfg.missing)
    return EmbedConfig(
        enabled=enabled,
        dashboards=dashboards,
        valid=valid,
        error=error,
        missing=tuple(dict.fromkeys(missing)),
    )


def embed_status_metadata() -> dict[str, Any]:
    cfg = embed_config()
    return {
        "enabled": cfg.enabled,
        "configured": cfg.configured,
        "dashboard_count": len(cfg.dashboards),
        "allowlist_valid": cfg.valid,
        "error": cfg.error,
        "missing": list(cfg.missing),
        "required_env": ["POSTHOG_EMBED_ENABLED", "POSTHOG_EMBED_DASHBOARDS"],
        "public_sharing_used": False,
        "iframe_allowed": False,
        "native_only": True,
    }


def _safe_iso(value: Any) -> str | None:
    return admin._safe_iso(value)


def _safe_upstream_text(value: Any, max_length: int) -> str | None:
    text = admin._clean_text(value, max_length)
    if text is None:
        return None
    text = _URL_RE.sub("[redacted]", text)
    text = _TOKEN_RE.sub("[redacted]", text)
    text = " ".join(text.split())
    return text[:max_length] or None


def _safe_insight_id(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    return text if _INSIGHT_ID_RE.fullmatch(text) else None


def _normalize_insight_type(raw: Mapping[str, Any]) -> str:
    candidates: list[Any] = [raw.get("type"), raw.get("insight_type")]
    filters = raw.get("filters")
    if isinstance(filters, Mapping):
        candidates.append(filters.get("insight"))
        candidates.append(filters.get("type"))
    for candidate in candidates:
        if isinstance(candidate, str):
            value = candidate.strip().lower()
            if value in _INSIGHT_TYPE_VALUES:
                return value
    return "unknown"


def _normalize_insight(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    insight_id = _safe_insight_id(raw.get("id"))
    short_id = _safe_insight_id(raw.get("short_id"))
    if not insight_id and not short_id:
        return None
    name = _safe_upstream_text(raw.get("name") or raw.get("title"), 160)
    description = _safe_upstream_text(raw.get("description"), 300)
    return {
        "id": insight_id,
        "short_id": short_id,
        "name": name or "Untitled insight",
        "description": description,
        "type": _normalize_insight_type(raw),
        "updated_at": _safe_iso(raw.get("updated_at")),
        "last_refresh": _safe_iso(raw.get("last_refresh")),
    }


def _project_dashboard(
    raw: Mapping[str, Any], config: EmbedDashboard, cfg: admin.PostHogAdminConfig
) -> dict[str, Any]:
    # Verify upstream identity when it is present; never trust an upstream URL.
    upstream_id = raw.get("id")
    if upstream_id is not None and str(upstream_id) != config.dashboard_id:
        raise admin.PostHogUpstreamError()
    insights: list[dict[str, Any]] = []
    seen: set[str] = set()
    candidates: list[Any] = []
    raw_tiles = raw.get("tiles")
    if isinstance(raw_tiles, list):
        candidates.extend(raw_tiles)
    raw_insights = raw.get("insights")
    if isinstance(raw_insights, list):
        candidates.extend(raw_insights)
    for candidate in candidates:
        if len(insights) >= MAX_INSIGHTS_PER_DASHBOARD:
            break
        if not isinstance(candidate, Mapping):
            continue
        nested = candidate.get("insight")
        item = nested if isinstance(nested, Mapping) else candidate
        normalized = _normalize_insight(item)
        if normalized is None:
            continue
        dedupe_key = f"{normalized['id'] or ''}:{normalized['short_id'] or ''}:{normalized['name']}"
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        insights.append(normalized)
    total_insights = len(candidates)
    fallback_url = (
        f"{cfg.api_host}/project/{cfg.project_id}/dashboard/{config.dashboard_id}"
        if cfg.api_host and cfg.project_id
        else None
    )
    return {
        "key": config.key,
        "dashboard_id": config.dashboard_id,
        "label": config.label,
        "description": config.description or None,
        "name": _safe_upstream_text(raw.get("name"), 160) or config.label,
        "created_at": _safe_iso(raw.get("created_at")),
        "updated_at": _safe_iso(raw.get("updated_at")),
        "insights": insights,
        "insight_count": len(insights),
        "total_insights": min(total_insights, 500),
        "insights_truncated": len(insights) >= MAX_INSIGHTS_PER_DASHBOARD,
        "posthog_url": fallback_url,
        "fallback_url": fallback_url,
        "native_panel": True,
    }


async def list_embeddable_dashboards() -> dict[str, Any]:
    """Fetch and project every allowlisted dashboard; fail closed on config."""

    cfg = embed_config()
    if not cfg.configured:
        raise admin.PostHogNotConfigured()
    admin_cfg = admin.admin_config()
    dashboards: list[dict[str, Any]] = []
    for entry in cfg.dashboards:
        upstream = await admin._posthog_request(
            "GET",
            f"/api/projects/{admin_cfg.project_id}/dashboards/{entry.dashboard_id}/",
        )
        dashboards.append(_project_dashboard(upstream, entry, admin_cfg))
    return {
        "status": "ok",
        "enabled": True,
        "generated_at": _now_iso(),
        "dashboard_count": len(dashboards),
        "dashboards": dashboards,
        "embed_policy": {
            "native_only": True,
            "public_sharing_used": False,
            "iframe_allowed": False,
            "posthog_js_used": False,
            "personal_api_key_exposed": False,
            "pii_fields_accepted": [],
            "csp_frame_src_changed": False,
        },
    }


def _host_allowlisted(url: str | None) -> bool:
    if not url:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme == "https" and parsed.hostname in admin.ALLOWED_API_HOSTS
