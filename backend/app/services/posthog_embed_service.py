"""Native, admin-only PostHog dashboard projections (#2171).

PostHog's public sharing / embed URLs are bearer capabilities and are forbidden
by the analytics privacy guardrail. This service therefore never accepts a
share/embed URL or token. Instead it parses a bounded server-only JSON
allowlist of dashboard ids, fetches each dashboard through the existing
server-side PostHog admin API helper, and projects only safe metadata, insight
descriptors and bounded numeric chart aggregates. The browser renders native
panels/charts and links out to the authenticated PostHog project; no iframe or
public token is used.
"""

from __future__ import annotations

import json
import math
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
MAX_CHART_INSIGHTS_PER_DASHBOARD = 6
MAX_CHART_SERIES = 6
MAX_CHART_POINTS = 90
MAX_CHART_ITEMS = 12
MAX_CHART_VALUE = 1_000_000_000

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
_NUMERIC_ID_RE = re.compile(r"^[0-9]{1,20}$")
_CHART_DATE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$"
)
_CHART_SERIES_TYPES = frozenset({"trends", "line", "sparkline"})
_CHART_BAR_TYPES = frozenset({"bar", "pie"})
_CHART_METRIC_TYPES = frozenset({"number", "bold_number"})
_CHART_TYPES = _CHART_SERIES_TYPES | _CHART_BAR_TYPES | _CHART_METRIC_TYPES
_QUERY_SOURCE_KIND_TYPES = {
    "trendsquery": "trends",
    "stickinessquery": "stickiness",
    "funnelsquery": "funnels",
    "pathsquery": "paths",
    "retentionquery": "retention",
    "lifecyclequery": "lifecycle",
}
_QUERY_DISPLAY_TYPES = {
    "boldnumber": "bold_number",
    "actionsnumber": "bold_number",
    "actionspie": "pie",
    "actionsbarvalue": "bar",
    "actionstable": "bar",
    "actionsbar": "trends",
    "actionslinegraph": "trends",
    "actionslinegraphcumulative": "trends",
    "actionsareagraph": "trends",
    "actionsunstructuredgraph": "trends",
    "actionsfunnel": "funnels",
}
_CHART_ERROR_CODES = frozenset(
    {
        "invalid_request",
        "not_configured",
        "not_found",
        "upstream_error",
        "upstream_timeout",
        "response_too_large",
        "invalid_insight_id",
        "invalid_numeric_data",
        "unrecognized_data",
    }
)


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
        "charts_native": True,
        "chart_insights_limit": MAX_CHART_INSIGHTS_PER_DASHBOARD,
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


def _type_from_display(raw: Mapping[str, Any]) -> str | None:
    for container_key in ("trendsFilter", "stickinessFilter", "retentionFilter"):
        container = raw.get(container_key)
        if isinstance(container, Mapping) and isinstance(container.get("display"), str):
            display_map = _QUERY_DISPLAY_TYPES.get(container["display"].strip().lower())
            if display_map:
                return display_map
    if isinstance(raw.get("display"), str):
        return _QUERY_DISPLAY_TYPES.get(raw["display"].strip().lower())
    return None


def _normalize_insight_type(raw: Mapping[str, Any]) -> str:
    # Modern PostHog insights store the display/query in a serialized-style
    # ``query`` object (InsightVizNode -> source.kind + source.*Filter.display).
    # Read only fixed enum keys and never echo/serialize any query payload.
    query = raw.get("query")
    source: Mapping[str, Any] | None = None
    if isinstance(query, Mapping):
        nested = query.get("source")
        source = nested if isinstance(nested, Mapping) else query
        if isinstance(source, Mapping):
            source_kind = source.get("kind")
            if isinstance(source_kind, str):
                base_type = _QUERY_SOURCE_KIND_TYPES.get(source_kind.strip().lower())
                if base_type:
                    display_type = _type_from_display(source)
                    if base_type == "trends" and display_type:
                        return display_type
                    if base_type == "stickiness" and display_type in {
                        "bar",
                        "pie",
                        "bold_number",
                        "trends",
                    }:
                        return display_type
                    return base_type
            display_type = _type_from_display(source)
            if display_type:
                return display_type
    candidates: list[Any] = [raw.get("type"), raw.get("insight_type")]
    filters = raw.get("filters")
    if isinstance(filters, Mapping):
        candidates.append(filters.get("insight"))
        candidates.append(filters.get("type"))
        filters_display = filters.get("display")
        if isinstance(filters_display, str):
            mapped = _QUERY_DISPLAY_TYPES.get(filters_display.strip().lower())
            if mapped:
                return mapped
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
        "chart": _chart_without_data("not_fetched"),
    }


def _chart_without_data(status: str, *, error_code: str | None = None) -> dict[str, Any]:
    chart: dict[str, Any] = {"status": status}
    if error_code:
        chart["error_code"] = error_code
    return chart


def _chart_error_code(exc: admin.PostHogAdminError) -> str:
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code in _CHART_ERROR_CODES:
        return code
    return "upstream_error"


def _chart_number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value < 0 or value > MAX_CHART_VALUE:
        return None
    return value


def _bounded_sum(values: list[int | float]) -> int | float:
    total: int | float = 0
    for value in values:
        total += value
        if total >= MAX_CHART_VALUE:
            return MAX_CHART_VALUE
    return total


def _safe_chart_date(value: Any) -> str | None:
    if not isinstance(value, str) or not _CHART_DATE_RE.fullmatch(value):
        return None
    date_part = value[:10]
    try:
        datetime.strptime(date_part, "%Y-%m-%d")
    except ValueError:
        return None
    return date_part


def _project_series_chart(result: Any) -> dict[str, Any]:
    if isinstance(result, Mapping):
        raw_series: list[Any] = [result] if isinstance(result.get("data"), list) else []
    elif isinstance(result, list):
        raw_series = result
    else:
        return _chart_without_data("unavailable", error_code="unrecognized_data")
    series_out: list[dict[str, Any]] = []
    truncated = len(raw_series) > MAX_CHART_SERIES
    for raw in raw_series:
        if len(series_out) >= MAX_CHART_SERIES:
            break
        if not isinstance(raw, Mapping):
            continue
        data = raw.get("data")
        if not isinstance(data, list):
            continue
        if len(data) > MAX_CHART_POINTS:
            truncated = True
        days = raw.get("days")
        days_list = days if isinstance(days, list) else None
        start = max(0, len(data) - MAX_CHART_POINTS)
        points: list[dict[str, Any]] = []
        for index in range(start, len(data)):
            value = _chart_number(data[index])
            if value is None:
                if data[index] is not None:
                    truncated = True
                continue
            if days_list is not None and index < len(days_list):
                label = _safe_chart_date(days_list[index])
                if label is None:
                    truncated = True
                    continue
            else:
                label = f"Point {len(points) + 1}"
            points.append({"label": label, "value": value})
        if not points:
            continue
        values = [point["value"] for point in points]
        series_out.append(
            {
                "name": f"Series {len(series_out) + 1}",
                "points": points,
                "last": values[-1],
                "total": _bounded_sum(values),
            }
        )
    if not series_out:
        return _chart_without_data("unavailable", error_code="invalid_numeric_data")
    return {
        "status": "ok",
        "kind": "series",
        "series": series_out,
        "truncated": truncated,
    }


def _project_bar_chart(result: Any) -> dict[str, Any]:
    if isinstance(result, Mapping):
        nested = result.get("results")
        raw_items = nested if isinstance(nested, list) else []
    elif isinstance(result, list):
        raw_items = result
    else:
        return _chart_without_data("unavailable", error_code="unrecognized_data")
    items: list[dict[str, Any]] = []
    truncated = len(raw_items) > MAX_CHART_ITEMS
    for raw in raw_items:
        if len(items) >= MAX_CHART_ITEMS:
            break
        if not isinstance(raw, Mapping):
            continue
        value: int | float | None = None
        # PostHog total-value/bar responses can include count=0 alongside the
        # real aggregated_value, so prefer aggregated_value before count.
        for key in ("aggregated_value", "value", "count"):
            candidate = raw.get(key)
            if candidate is not None:
                value = _chart_number(candidate)
                if value is not None:
                    break
        if value is None:
            if any(raw.get(key) is not None for key in ("aggregated_value", "value", "count")):
                truncated = True
            continue
        items.append({"label": f"Item {len(items) + 1}", "value": value})
    if not items:
        return _chart_without_data("unavailable", error_code="invalid_numeric_data")
    return {
        "status": "ok",
        "kind": "bar",
        "items": items,
        "truncated": truncated,
    }


def _metric_number(result: Any) -> int | float | None:
    if isinstance(result, bool):
        return None
    if isinstance(result, (int, float)):
        return _chart_number(result)
    if isinstance(result, Mapping):
        for key in ("aggregated_value", "value", "number", "count"):
            if key in result:
                value = _chart_number(result.get(key))
                if value is not None:
                    return value
        return None
    if isinstance(result, list) and len(result) == 1:
        return _metric_number(result[0])
    return None


def _project_metric_chart(result: Any) -> dict[str, Any]:
    value = _metric_number(result)
    if value is None:
        return _chart_without_data("unavailable", error_code="invalid_numeric_data")
    return {"status": "ok", "kind": "metric", "value": value}


def _project_chart(insight_type: str, upstream: Mapping[str, Any]) -> dict[str, Any]:
    if insight_type in _CHART_SERIES_TYPES:
        return _project_series_chart(upstream.get("result"))
    if insight_type in _CHART_BAR_TYPES:
        return _project_bar_chart(upstream.get("result"))
    if insight_type in _CHART_METRIC_TYPES:
        return _project_metric_chart(upstream.get("result"))
    return _chart_without_data("unsupported_type")


def _chart_fetch_id(insight: Mapping[str, Any]) -> str | None:
    insight_id = insight.get("id")
    if isinstance(insight_id, str) and _NUMERIC_ID_RE.fullmatch(insight_id):
        return insight_id
    short_id = insight.get("short_id")
    if isinstance(short_id, str) and _INSIGHT_ID_RE.fullmatch(short_id):
        return short_id
    return None


async def _fetch_insight_chart(
    insight: Mapping[str, Any], cfg: admin.PostHogAdminConfig
) -> dict[str, Any]:
    insight_type = insight.get("type")
    if not isinstance(insight_type, str) or insight_type not in _CHART_TYPES:
        return _chart_without_data("unsupported_type")
    fetch_id = _chart_fetch_id(insight)
    if not fetch_id:
        return _chart_without_data("unavailable", error_code="invalid_insight_id")
    try:
        upstream = await admin._posthog_request(
            "GET",
            f"/api/projects/{cfg.project_id}/insights/{fetch_id}/",
            params={"refresh": "force_cache"},
        )
    except admin.PostHogAdminError as exc:
        return _chart_without_data("unavailable", error_code=_chart_error_code(exc))
    except Exception:
        return _chart_without_data("unavailable", error_code="upstream_error")
    try:
        return _project_chart(insight_type, upstream)
    except Exception:
        return _chart_without_data("unavailable", error_code="unrecognized_data")


async def _attach_native_charts(
    dashboard: dict[str, Any], cfg: admin.PostHogAdminConfig
) -> None:
    for index, insight in enumerate(dashboard["insights"]):
        if index >= MAX_CHART_INSIGHTS_PER_DASHBOARD:
            insight["chart"] = _chart_without_data("not_fetched")
            continue
        insight["chart"] = await _fetch_insight_chart(insight, cfg)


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
        "chart_insights_limit": MAX_CHART_INSIGHTS_PER_DASHBOARD,
        "chart_insights_truncated": len(insights) > MAX_CHART_INSIGHTS_PER_DASHBOARD,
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
        dashboard = _project_dashboard(upstream, entry, admin_cfg)
        await _attach_native_charts(dashboard, admin_cfg)
        dashboards.append(dashboard)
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
            "charts_native": True,
            "chart_data_projected_server_side": True,
            "chart_raw_labels_included": False,
            "chart_queries_included": False,
            "chart_insights_limit": MAX_CHART_INSIGHTS_PER_DASHBOARD,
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
