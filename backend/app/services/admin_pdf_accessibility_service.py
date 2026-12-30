"""Admin-only PDF accessibility and tagging status analytics (issue #2149).

Data boundary
-------------
Reads only persisted aggregate metadata: ``compilations`` template/plan/compiler
dimensions and the bounded ``compilations.pdf_accessibility`` JSONB written at
compile finalization (migration 0115). The report contains only allowlisted
status labels, a normalized BCP 47 primary/region language tag, allowlisted
failure codes, and bounded compiler/validator identity fields. PDF bytes,
extracted text, LaTeX source, user ids, job ids, resume ids, file paths and
content hashes are never selected or returned.

Durability
----------
The accessibility report is stored durably on the compilation row instead of
inside the 40-day ``job_finalizations.result_payload``. Compilations created
before migration 0115 have no stored report and are counted as missing/unknown
rather than silently dropped; the API accepts at most 366 days.

Honesty
-------
Tagging and PDF/UA status are diagnostic metadata, not a compliance claim.
``tagged`` distinguishes ``no`` (parsed catalog without tagging markers) from
``unknown`` (catalog unparseable or report missing). ``pdfua_status`` is
``pass``/``fail`` only when a veraPDF validator result was persisted for the
compile; missing or failed validation is ``not_validated``/``unavailable`` and
is never promoted to a pass here.

Suppression
-----------
Template, plan and template+plan groups with fewer than five compilations are
hidden, and all metrics are withheld when the filtered selection itself has
fewer than five compilations OR any group/template/plan bucket is hidden
(complementary suppression prevents differencing a hidden group out of the
totals). Language and compiler-identity buckets under five are folded into an
explicit ``other`` bucket. Document-controlled ``/Lang`` values are normalized
to primary language plus optional allowlisted region; non-standard values are
never returned raw and are folded into ``other``. Reconciliation numeric counts
are null whenever suppression applies (booleans are retained).
"""

from __future__ import annotations

import json
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import PLAN_FAMILY_ALIASES, resolve_plan_family
from ..database import models
from .analytics_definitions import cohort_context, exclude_internal_user
from .render_engine.quality import (
    ACCESSIBILITY_FAILURE_MESSAGES,
    normalize_language_tag,
)
from .render_engine.tagged_pdf import (
    TAGGING_FALLBACK_MESSAGES,
    TAGGING_FALLBACK_REASONS,
)

Compilation = models.Compilation
ResumeTemplate = models.ResumeTemplate

SCHEMA_VERSION = 1
MIN_GROUP_COMPILATIONS = 5
MAX_RANGE_DAYS = 366
MAX_ROWS = 200_000
ISSUE_URL = "https://github.com/sanskarpan/Latexy/issues/1288"
ISSUE_REFERENCE = "#1288"
OTHER_BUCKET = "other"
OTHER_BUCKET_LABEL = "Other (folded buckets under 5)"
OTHER_LANGUAGE_LABEL = "Other / non-standard (folded under 5)"

TAGGED_VALUES: tuple[str, ...] = ("yes", "no", "unknown")
STRUCTURE_VALUES: tuple[str, ...] = ("present", "missing", "unknown")
PDFUA_VALUES: tuple[str, ...] = ("pass", "fail", "not_validated", "unavailable")
VALIDATOR_VALUES: tuple[str, ...] = ("verapdf", "none")
TAGGING_STATUS_VALUES: tuple[str, ...] = ("not_requested", "applied", "fallback")
VALIDATOR_FLAVOUR_VALUES: tuple[str, ...] = ("ua1", "ua2")

_PLAN_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,49}$")
_COMPILER_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

DISCLOSURE = (
    "PDF accessibility and tagging metadata is experimental diagnostic telemetry, "
    "not a PDF/UA compliance claim. Only a persisted veraPDF result counts as "
    "validator evidence; unvalidated compilations are not validated as PDF/UA."
)
SUPPRESSION_RULE = (
    "Hide template/plan groups with fewer than 5 compilations; suppress all metrics "
    "when the filtered selection has fewer than 5 compilations or any dimension has "
    "a hidden group (complementary suppression prevents differencing hidden groups). "
    "Language and compiler-identity buckets under 5 are folded into 'other'."
)


def _normalize_plan(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    if not _PLAN_PATTERN.fullmatch(normalized):
        raise ValueError("plan must be a bounded lowercase plan identifier")
    return resolve_plan_family(normalized) if normalized in PLAN_FAMILY_ALIASES else normalized[:32]


def _normalize_template(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    normalized = str(value).strip()
    if not normalized:
        return None
    try:
        return str(uuid.UUID(normalized))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("template_id must be a valid UUID") from exc


def _resolve_period(
    *,
    days: int,
    start_date: date | None,
    end_date: date | None,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    current = now or datetime.now(timezone.utc)
    if end_date is not None:
        end_at = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=timezone.utc)
    else:
        end_at = current
    if start_date is not None:
        start_at = datetime.combine(start_date, time.min, tzinfo=timezone.utc)
    else:
        start_at = end_at - timedelta(days=max(1, min(int(days), MAX_RANGE_DAYS)))
    if start_at >= end_at:
        raise ValueError("start_date must be before end_date")
    if end_at - start_at > timedelta(days=MAX_RANGE_DAYS):
        raise ValueError("date range cannot exceed 366 days")
    return start_at, end_at


def _bounded_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > limit or any(ord(char) < 32 or ord(char) == 127 for char in text):
        return None
    return text


def _reject(value: Any, allowed: tuple[str, ...], fallback: str) -> str:
    return value if isinstance(value, str) and value in allowed else fallback


def _normalize_compiler(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if _COMPILER_PATTERN.fullmatch(normalized):
        return normalized
    return None


def _parse_accessibility_report(raw: Any) -> dict[str, Any] | None:
    """Validate stored report shape. Invalid raw values are never echoed back."""

    if raw is None:
        return None
    if isinstance(raw, (str, bytes, bytearray)):
        text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else raw
        if len(text) > 4096:
            return None
        try:
            raw = json.loads(text)
        except (TypeError, ValueError):
            return None
    if not isinstance(raw, Mapping) or raw.get("schema_version") != SCHEMA_VERSION:
        return None

    tagged = _reject(raw.get("tagged"), TAGGED_VALUES, "unknown")
    structure_tree = _reject(raw.get("structure_tree"), STRUCTURE_VALUES, "unknown")
    pdfua_status = _reject(raw.get("pdfua_status"), PDFUA_VALUES, "unavailable")
    validator = _reject(raw.get("validator"), VALIDATOR_VALUES, "none")
    failure_reason = raw.get("failure_reason")
    if not isinstance(failure_reason, str) or failure_reason not in ACCESSIBILITY_FAILURE_MESSAGES:
        failure_reason = None
    if pdfua_status in ("pass", "fail") and validator != "verapdf":
        # Never promote an unvalidated or malformed record into validator evidence.
        pdfua_status = "unavailable"
        validator = "none"
        failure_reason = "verapdf_unavailable"

    language: str | None = None
    raw_language = raw.get("language")
    if isinstance(raw_language, str) and raw_language.strip():
        normalized_language = normalize_language_tag(raw_language)
        # A document-controlled non-standard tag is never returned raw. It is
        # folded into the constant "other" bucket for aggregation.
        language = normalized_language if normalized_language is not None else OTHER_BUCKET
    compiler = _normalize_compiler(raw.get("compiler"))
    tagging_status = _reject(raw.get("tagging_status"), TAGGING_STATUS_VALUES, "not_requested")
    raw_fallback_reason = raw.get("tagging_fallback_reason")
    tagging_fallback_reason = (
        raw_fallback_reason
        if isinstance(raw_fallback_reason, str) and raw_fallback_reason in TAGGING_FALLBACK_REASONS
        else None
    )
    if tagging_status == "applied" and (tagged != "yes" or structure_tree != "present"):
        tagging_status = "fallback"
        tagging_fallback_reason = tagging_fallback_reason or "untagged_output"
    elif tagging_status == "fallback" and tagging_fallback_reason is None:
        tagging_fallback_reason = "verification_failed"
    elif tagging_status == "not_requested":
        tagging_fallback_reason = None
    validator_flavour = raw.get("validator_flavour")
    if validator_flavour not in VALIDATOR_FLAVOUR_VALUES or validator != "verapdf":
        validator_flavour = None
    return {
        "tagged": tagged,
        "structure_tree": structure_tree,
        "pdfua_status": pdfua_status,
        "validator": validator,
        "validator_version": _bounded_text(raw.get("validator_version"), 80),
        "validator_flavour": validator_flavour,
        "language": language,
        "failure_reason": failure_reason,
        "tagging_status": tagging_status,
        "tagging_fallback_reason": tagging_fallback_reason,
        "compiler": compiler,
        "compiler_version": _bounded_text(raw.get("compiler_version"), 200),
        "engine_fingerprint": _bounded_text(raw.get("engine_fingerprint"), 500),
    }


@dataclass
class _Counts:
    compilations: int = 0
    tagged: Counter = field(default_factory=Counter)
    structure_tree: Counter = field(default_factory=Counter)
    pdfua_status: Counter = field(default_factory=Counter)
    validator: Counter = field(default_factory=Counter)
    languages: Counter = field(default_factory=Counter)
    language_missing: int = 0
    failure_reasons: Counter = field(default_factory=Counter)
    tagging_status: Counter = field(default_factory=Counter)
    tagging_fallback_reasons: Counter = field(default_factory=Counter)
    compiler_versions: Counter = field(default_factory=Counter)
    missing_reports: int = 0
    invalid_reports: int = 0

    def _add_unavailable(self, *, compiler_name: str, reason: str) -> None:
        self.tagged["unknown"] += 1
        self.structure_tree["unknown"] += 1
        self.pdfua_status["unavailable"] += 1
        self.validator["none"] += 1
        self.language_missing += 1
        self.failure_reasons[reason] += 1
        self.tagging_status["not_requested"] += 1
        self.compiler_versions[(compiler_name, None, None)] += 1

    def add(self, raw: Any, *, compilation_compiler: Any) -> None:
        self.compilations += 1
        fallback_compiler = _normalize_compiler(compilation_compiler)
        compiler_name = fallback_compiler or "unknown"
        if raw is None:
            self.missing_reports += 1
            self._add_unavailable(compiler_name=compiler_name, reason="report_missing")
            return
        report = _parse_accessibility_report(raw)
        if report is None:
            self.invalid_reports += 1
            self._add_unavailable(compiler_name=compiler_name, reason="report_invalid")
            return

        self.tagged[report["tagged"]] += 1
        self.structure_tree[report["structure_tree"]] += 1
        self.pdfua_status[report["pdfua_status"]] += 1
        self.validator[report["validator"]] += 1
        if report["language"] is None:
            self.language_missing += 1
        else:
            self.languages[report["language"]] += 1
        if report["failure_reason"] is not None:
            self.failure_reasons[report["failure_reason"]] += 1
        self.tagging_status[report["tagging_status"]] += 1
        if report["tagging_fallback_reason"] is not None:
            self.tagging_fallback_reasons[report["tagging_fallback_reason"]] += 1
        compiler_name = report["compiler"] or compiler_name
        self.compiler_versions[
            (compiler_name, report["compiler_version"], report["engine_fingerprint"])
        ] += 1


def _metrics(counts: _Counts) -> dict[str, Any]:
    total = counts.compilations
    language_rows: list[dict[str, Any]] = []
    folded_languages = 0
    for language, count in counts.languages.items():
        count_value = int(count)
        if language == OTHER_BUCKET or count_value < MIN_GROUP_COMPILATIONS:
            folded_languages += count_value
        else:
            language_rows.append({"language": language, "compilations": count_value})
    if folded_languages:
        language_rows.append(
            {
                "language": OTHER_BUCKET,
                "label": OTHER_LANGUAGE_LABEL,
                "compilations": folded_languages,
            }
        )
    language_rows.sort(key=lambda item: (-item["compilations"], item["language"]))

    compiler_rows: list[dict[str, Any]] = []
    folded_compilers = 0
    for (compiler, compiler_version, engine_fingerprint), count in counts.compiler_versions.items():
        count_value = int(count)
        if compiler == OTHER_BUCKET or count_value < MIN_GROUP_COMPILATIONS:
            folded_compilers += count_value
        else:
            compiler_rows.append(
                {
                    "compiler": compiler,
                    "compiler_version": compiler_version,
                    "engine_fingerprint": engine_fingerprint,
                    "compilations": count_value,
                }
            )
    if folded_compilers:
        compiler_rows.append(
            {
                "compiler": OTHER_BUCKET,
                "compiler_version": None,
                "engine_fingerprint": None,
                "label": OTHER_BUCKET_LABEL,
                "compilations": folded_compilers,
            }
        )
    compiler_rows.sort(
        key=lambda item: (
            -item["compilations"],
            item["compiler"],
            item["compiler_version"] or "",
            item["engine_fingerprint"] or "",
        )
    )

    return {
        "compilations": total,
        "tagged": {value: int(counts.tagged.get(value, 0)) for value in TAGGED_VALUES},
        "structure_tree": {
            value: int(counts.structure_tree.get(value, 0)) for value in STRUCTURE_VALUES
        },
        "pdfua_status": {
            value: int(counts.pdfua_status.get(value, 0)) for value in PDFUA_VALUES
        },
        "validator": {value: int(counts.validator.get(value, 0)) for value in VALIDATOR_VALUES},
        "language": {
            "present": max(0, total - counts.language_missing),
            "missing": counts.language_missing,
            "languages": language_rows,
        },
        "failure_reasons": [
            {
                "reason": reason,
                "label": ACCESSIBILITY_FAILURE_MESSAGES.get(reason, reason),
                "count": int(count),
            }
            for reason, count in sorted(
                counts.failure_reasons.items(), key=lambda item: (-item[1], item[0])
            )
            if count > 0
        ],
        "tagging_status": {
            value: int(counts.tagging_status.get(value, 0)) for value in TAGGING_STATUS_VALUES
        },
        "tagging_fallback_reasons": [
            {
                "reason": reason,
                "label": TAGGING_FALLBACK_MESSAGES.get(reason, reason),
                "count": int(count),
            }
            for reason, count in sorted(
                counts.tagging_fallback_reasons.items(), key=lambda item: (-item[1], item[0])
            )
            if count > 0
        ],
        "compiler_versions": compiler_rows,
    }


def _hidden_counts(
    by_template: dict[str, _Counts],
    by_plan: dict[str, _Counts],
    by_group: dict[tuple[str, str], _Counts],
) -> dict[str, int]:
    return {
        "template": sum(
            1 for counts in by_template.values() if counts.compilations < MIN_GROUP_COMPILATIONS
        ),
        "plan": sum(
            1 for counts in by_plan.values() if counts.compilations < MIN_GROUP_COMPILATIONS
        ),
        "template_plan": sum(
            1 for counts in by_group.values() if counts.compilations < MIN_GROUP_COMPILATIONS
        ),
    }


async def pdf_accessibility_snapshot(
    db: AsyncSession,
    *,
    days: int = 30,
    start_date: date | None = None,
    end_date: date | None = None,
    template_id: str | None = None,
    plan: str | None = None,
    include_internal: bool = False,
) -> dict[str, Any]:
    """Return aggregate PDF accessibility/tagging status by template and plan."""

    start_at, end_at = _resolve_period(days=days, start_date=start_date, end_date=end_date)
    plan_filter = _normalize_plan(plan)
    template_filter = _normalize_template(template_id)

    filters: list[Any] = [
        Compilation.created_at >= start_at,
        Compilation.created_at < end_at,
        Compilation.status == "completed",
    ]
    if plan_filter is not None:
        filters.append(Compilation.plan_family == plan_filter)
    if template_filter is not None:
        filters.append(Compilation.template_id == template_filter)
    internal_filter = exclude_internal_user(
        Compilation.user_id, include_internal=include_internal
    )
    if internal_filter is not None:
        filters.append(internal_filter)

    stmt = (
        select(
            Compilation.template_id,
            Compilation.plan_family,
            Compilation.compiler,
            Compilation.pdf_accessibility,
            ResumeTemplate.name.label("template_name"),
        )
        .outerjoin(ResumeTemplate, ResumeTemplate.id == Compilation.template_id)
        .where(*filters)
        # Newest first so a MAX_ROWS truncation never silently keeps only old rows.
        .order_by(Compilation.created_at.desc(), Compilation.id.desc())
        .limit(MAX_ROWS + 1)
    )
    rows = (await db.execute(stmt)).all()
    truncated = len(rows) > MAX_ROWS
    if truncated:
        rows = rows[:MAX_ROWS]

    overall = _Counts()
    by_template: dict[str, _Counts] = defaultdict(_Counts)
    by_plan: dict[str, _Counts] = defaultdict(_Counts)
    by_group: dict[tuple[str, str], _Counts] = defaultdict(_Counts)
    template_labels: dict[str, str] = {}

    for row in rows:
        raw_template_id = getattr(row, "template_id", None)
        template_key = str(raw_template_id) if raw_template_id else "untemplated"
        raw_plan = getattr(row, "plan_family", None)
        plan_key = str(raw_plan).strip().lower() if isinstance(raw_plan, str) and raw_plan.strip() else "unknown"
        raw_name = getattr(row, "template_name", None)
        if template_key == "untemplated":
            template_labels.setdefault(template_key, "Untemplated")
        elif isinstance(raw_name, str) and raw_name.strip():
            template_labels.setdefault(template_key, raw_name.strip()[:255])
        else:
            template_labels.setdefault(template_key, template_key)
        compiler = getattr(row, "compiler", None)
        raw_accessibility = getattr(row, "pdf_accessibility", None)

        overall.add(raw_accessibility, compilation_compiler=compiler)
        by_template[template_key].add(raw_accessibility, compilation_compiler=compiler)
        by_plan[plan_key].add(raw_accessibility, compilation_compiler=compiler)
        by_group[(template_key, plan_key)].add(raw_accessibility, compilation_compiler=compiler)

    filtered_suppressed = (
        0 < overall.compilations < MIN_GROUP_COMPILATIONS
    )
    hidden_all = _hidden_counts(by_template, by_plan, by_group)
    has_hidden_groups = any(hidden_all.values())
    complementary_suppressed = has_hidden_groups and not filtered_suppressed
    suppressed = filtered_suppressed or has_hidden_groups
    hidden = hidden_all
    if suppressed:
        groups: list[dict[str, Any]] = []
        template_rows: list[dict[str, Any]] = []
        plan_rows: list[dict[str, Any]] = []
        totals = _metrics(_Counts())
    else:
        groups = []
        for (template_key, plan_key), counts in by_group.items():
            if counts.compilations < MIN_GROUP_COMPILATIONS:
                continue
            groups.append(
                {
                    "template_id": None if template_key == "untemplated" else template_key,
                    "template_label": template_labels.get(template_key, template_key),
                    "plan": plan_key,
                    **_metrics(counts),
                }
            )
        groups.sort(key=lambda row: (-row["compilations"], row["template_label"], row["plan"]))

        template_rows = []
        for template_key, counts in by_template.items():
            if counts.compilations < MIN_GROUP_COMPILATIONS:
                continue
            template_rows.append(
                {
                    "template_id": None if template_key == "untemplated" else template_key,
                    "template_label": template_labels.get(template_key, template_key),
                    **_metrics(counts),
                }
            )
        template_rows.sort(key=lambda row: (-row["compilations"], row["template_label"]))

        plan_rows = []
        for plan_key, counts in by_plan.items():
            if counts.compilations < MIN_GROUP_COMPILATIONS:
                continue
            plan_rows.append({"plan": plan_key, **_metrics(counts)})
        plan_rows.sort(key=lambda row: (-row["compilations"], row["plan"]))
        totals = _metrics(overall)

    saved_key = {
        "template": template_filter,
        "plan": plan_filter,
    }
    if suppressed:
        rows_scanned = None
        joined_finalizations = None
        missing_reports = None
        invalid_reports = None
        missing_or_invalid_reports = None
        invalid_records = None
    else:
        rows_scanned = len(rows)
        joined_finalizations = overall.compilations
        missing_reports = overall.missing_reports
        invalid_reports = overall.invalid_reports
        missing_or_invalid_reports = overall.missing_reports + overall.invalid_reports
        invalid_records = overall.invalid_reports
    return {
        "schema_version": SCHEMA_VERSION,
        "days": days,
        "period": {
            "start": start_at.isoformat(),
            "end": end_at.isoformat(),
            "days": round((end_at - start_at).total_seconds() / 86_400, 2),
            "timezone": "UTC",
            "half_open": True,
        },
        "filters": {
            "days": days,
            "start_date": start_date.isoformat() if start_date else None,
            "end_date": end_date.isoformat() if end_date else None,
            "template_id": saved_key["template"],
            "plan": saved_key["plan"],
            "include_internal": bool(include_internal),
        },
        "cohort": await cohort_context(db, include_internal=include_internal),
        "minimum_compilations": MIN_GROUP_COMPILATIONS,
        "suppressed": suppressed,
        "suppression": {
            "minimum_compilations": MIN_GROUP_COMPILATIONS,
            "rule": SUPPRESSION_RULE,
            "filtered_suppressed": filtered_suppressed,
            "complementary_suppressed": complementary_suppressed,
            "folded_bucket_threshold": MIN_GROUP_COMPILATIONS,
            "folded_bucket_label": OTHER_BUCKET_LABEL,
            "hidden_groups": hidden["template_plan"],
            "hidden_templates": hidden["template"],
            "hidden_plans": hidden["plan"],
            "by_dimension": {
                "template": hidden["template"],
                "plan": hidden["plan"],
                "template_plan": hidden["template_plan"],
            },
        },
        "experimental": True,
        "pdfua_compliance_claimed": False,
        "pdfua_validator_evidence_required": True,
        "issue_url": ISSUE_URL,
        "issue_reference": ISSUE_REFERENCE,
        "disclosure": DISCLOSURE,
        "labels": {
            "experimental": "Experimental",
            "unvalidated": "Experimental — not validated as PDF/UA",
            "not_validated": "Not validated as PDF/UA",
        },
        "definitions": {
            "tagged": (
                "yes = PDF catalog declares /MarkInfo /Marked true; no = parsed catalog "
                "without tagging markers; unknown = catalog could not be parsed or report is missing."
            ),
            "structure_tree": (
                "present = catalog declares /StructTreeRoot; missing = parsed catalog without "
                "it; unknown = catalog could not be parsed or report is missing."
            ),
            "pdfua_status": (
                "pass/fail only when a persisted veraPDF result exists for the compile; "
                "not_validated/unavailable never imply compliance."
            ),
            "language": (
                "Catalog /Lang normalized to BCP 47 primary language plus optional allowlisted "
                "region; missing/invalid values are not shown raw and non-standard tags are "
                "folded into 'other'. Buckets under 5 compilations are folded into 'other'."
            ),
            "failure_reason": "Allowlisted code only; never raw validator output or document text.",
            "tagging_status": (
                "not_requested = pilot flag/compiler/guards did not request tagging; applied = "
                "tagged yes and structure tree present were proven; fallback = untagged fallback "
                "with an allowlisted reason. Diagnostic metadata only, not a compliance claim."
            ),
            "tagging_fallback_reason": (
                "Allowlisted fallback reason only; never raw document or compiler output."
            ),
            "validator_flavour": "ua1/ua2 only when veraPDF produced validator evidence.",
            "compiler": (
                "Persisted compile compiler, compiler version and engine fingerprint from the "
                "compile log/probe/known profile; identity buckets under 5 fold into 'other'."
            ),
        },
        "retention": {
            "source": "compilations.pdf_accessibility (migration 0115)",
            "durable_with_compilation": True,
            "max_query_days": MAX_RANGE_DAYS,
            "pre_migration_rows": "missing/unknown",
            "note": (
                "Accessibility metadata is stored durably on the compilation row and does not "
                "expire with the 40-day job_finalizations payload. Compilations created before "
                "migration 0115 have no stored report and count as missing/unknown."
            ),
        },
        "totals": totals,
        "groups": groups,
        "by_template": template_rows,
        "by_plan": plan_rows,
        "reconciliation": {
            "rows_scanned": rows_scanned,
            "rows_truncated": truncated,
            "joined_finalizations": joined_finalizations,
            "missing_reports": missing_reports,
            "invalid_reports": invalid_reports,
            "missing_or_invalid_reports": missing_or_invalid_reports,
            "invalid_records": invalid_records,
            "hidden_by_suppression": suppressed,
            "source": "compilations.pdf_accessibility durable compilation metadata (0115)",
        },
        "privacy": {
            "aggregate_only": True,
            "per_user_rows": False,
            "document_content_stored": False,
            "content_fields_read": [
                "compilation template/plan/compiler dimensions",
                "compilation creation timestamp",
                "compilation owner flag (cohort filter only)",
                "compilations.pdf_accessibility allowlisted report fields",
                "template display label",
            ],
            "content_fields_excluded": [
                "PDF bytes and extracted PDF text",
                "LaTeX source",
                "document content and titles",
                "user, job, resume and document identifiers",
                "PDF/source content hashes and storage paths",
                "raw validator output",
                "raw document /Lang tags",
                "per-document and per-user rows",
            ],
        },
        "notes": [
            "PDF accessibility metadata is experimental diagnostic telemetry, not a PDF/UA compliance claim.",
            "Tagged unknown means the catalog could not be inspected or the report is missing; it is distinct from tagged no and pdfua fail.",
            "PDF/UA pass/fail requires persisted veraPDF validator evidence from the compile; unvalidated compilations are never marked compliant.",
            "Language metadata is normalized to primary language plus optional allowlisted region; non-standard tags are never returned raw and fold into 'other'.",
            "Template and plan groups with fewer than 5 compilations are suppressed; small filtered cohorts or any hidden group withhold all metrics (complementary suppression) and null reconciliation counts.",
            "Language and compiler-identity buckets under 5 compilations are folded into an explicit 'other' bucket; reconciliation counts are withheld whenever suppression applies.",
            "Accessibility status is stored durably on compilations (migration 0115); pre-migration rows report unknown/missing rather than being dropped, and query windows are capped at 366 days.",
            "Only aggregate counts are returned; no PDF bytes, extracted text, LaTeX source, per-user rows or document identifiers are stored or returned.",
            "Tagging status reports the configured tagging path only; applied requires observed tagged yes and structure tree present and is never a PDF/UA compliance claim.",
            f"Tracking issue: {ISSUE_URL}",
        ],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


__all__ = [
    "DISCLOSURE",
    "ISSUE_REFERENCE",
    "ISSUE_URL",
    "MIN_GROUP_COMPILATIONS",
    "OTHER_BUCKET",
    "OTHER_BUCKET_LABEL",
    "pdf_accessibility_snapshot",
]
