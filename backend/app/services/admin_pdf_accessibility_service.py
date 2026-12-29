"""Admin-only PDF accessibility and tagging status analytics (issue #2149).

Data boundary
-------------
Reads only persisted aggregate metadata: ``compilations`` template/plan/compiler
dimensions joined to ``job_finalizations.result_payload -> pdf_quality ->
accessibility``. The accessibility report contains only allowlisted status
labels, a bounded BCP 47 language tag, allowlisted failure codes, and bounded
compiler identity fields. PDF bytes, extracted text, LaTeX source, user ids,
job ids, resume ids, file paths and content hashes are never selected or
returned.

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
fewer than five compilations.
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
    valid_language_tag,
)

Compilation = models.Compilation
JobFinalization = models.JobFinalization
ResumeTemplate = models.ResumeTemplate

SCHEMA_VERSION = 1
MIN_GROUP_COMPILATIONS = 5
MAX_RANGE_DAYS = 366
MAX_ROWS = 200_000
MAX_LANGUAGES = 10
MAX_COMPILER_IDENTITIES = 10
ISSUE_URL = "https://github.com/sanskarpan/Latexy/issues/1288"
ISSUE_REFERENCE = "#1288"

TAGGED_VALUES: tuple[str, ...] = ("yes", "no", "unknown")
STRUCTURE_VALUES: tuple[str, ...] = ("present", "missing", "unknown")
PDFUA_VALUES: tuple[str, ...] = ("pass", "fail", "not_validated", "unavailable")
VALIDATOR_VALUES: tuple[str, ...] = ("verapdf", "none")

_PLAN_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,49}$")
_COMPILER_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

DISCLOSURE = (
    "PDF accessibility and tagging metadata is experimental diagnostic telemetry, "
    "not a PDF/UA compliance claim. Only a persisted veraPDF result counts as "
    "validator evidence; unvalidated compilations are not validated as PDF/UA."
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
    if not text or len(text) > limit or any(ord(char) < 32 for char in text):
        return None
    return text


def _reject(value: Any, allowed: tuple[str, ...], fallback: str) -> str:
    return value if isinstance(value, str) and value in allowed else fallback


def _parse_accessibility_report(raw: Any) -> dict[str, Any] | None:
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

    language_value = raw.get("language")
    language = language_value if valid_language_tag(language_value) else None
    compiler_raw = raw.get("compiler")
    compiler = (
        compiler_raw.strip().lower()
        if isinstance(compiler_raw, str) and _COMPILER_PATTERN.fullmatch(compiler_raw.strip().lower())
        else None
    )
    return {
        "tagged": tagged,
        "structure_tree": structure_tree,
        "pdfua_status": pdfua_status,
        "validator": validator,
        "validator_version": _bounded_text(raw.get("validator_version"), 80),
        "language": language,
        "failure_reason": failure_reason,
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
    compiler_versions: Counter = field(default_factory=Counter)
    missing_reports: int = 0
    invalid_reports: int = 0

    def add(self, raw: Any, *, compilation_compiler: Any) -> None:
        self.compilations += 1
        fallback_compiler = compilation_compiler if (
            isinstance(compilation_compiler, str)
            and _COMPILER_PATTERN.fullmatch(compilation_compiler.strip().lower())
        ) else None
        report = _parse_accessibility_report(raw)
        if report is None:
            self.missing_reports += 1
            self.invalid_reports += 1
            self.tagged["unknown"] += 1
            self.structure_tree["unknown"] += 1
            self.pdfua_status["unavailable"] += 1
            self.validator["none"] += 1
            self.language_missing += 1
            self.failure_reasons["report_missing"] += 1
            compiler_name = fallback_compiler.strip().lower() if fallback_compiler else "unknown"
            self.compiler_versions[(compiler_name, None, None)] += 1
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
        compiler_name = report["compiler"] or (
            fallback_compiler.strip().lower() if fallback_compiler else "unknown"
        )
        self.compiler_versions[
            (compiler_name, report["compiler_version"], report["engine_fingerprint"])
        ] += 1


def _metrics(counts: _Counts) -> dict[str, Any]:
    total = counts.compilations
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
            "languages": [
                {"language": language, "compilations": int(count)}
                for language, count in sorted(
                    counts.languages.items(), key=lambda item: (-item[1], item[0])
                )[:MAX_LANGUAGES]
            ],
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
        "compiler_versions": [
            {
                "compiler": compiler,
                "compiler_version": compiler_version,
                "engine_fingerprint": engine_fingerprint,
                "compilations": int(count),
            }
            for (compiler, compiler_version, engine_fingerprint), count in sorted(
                counts.compiler_versions.items(),
                key=lambda item: (-item[1], item[0][0], item[0][1] or "", item[0][2] or ""),
            )[:MAX_COMPILER_IDENTITIES]
        ],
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

    accessibility = JobFinalization.result_payload["pdf_quality"]["accessibility"]
    stmt = (
        select(
            Compilation.template_id,
            Compilation.plan_family,
            Compilation.compiler,
            ResumeTemplate.name.label("template_name"),
            accessibility.label("accessibility"),
        )
        .join(JobFinalization, JobFinalization.job_id == Compilation.job_id)
        .outerjoin(ResumeTemplate, ResumeTemplate.id == Compilation.template_id)
        .where(*filters)
        .order_by(Compilation.created_at, Compilation.id)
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
        raw_accessibility = getattr(row, "accessibility", None)

        overall.add(raw_accessibility, compilation_compiler=compiler)
        by_template[template_key].add(raw_accessibility, compilation_compiler=compiler)
        by_plan[plan_key].add(raw_accessibility, compilation_compiler=compiler)
        by_group[(template_key, plan_key)].add(raw_accessibility, compilation_compiler=compiler)

    filtered_suppressed = (
        0 < overall.compilations < MIN_GROUP_COMPILATIONS
    )
    hidden_all = _hidden_counts(by_template, by_plan, by_group)
    if filtered_suppressed:
        hidden = {
            "template": len(by_template),
            "plan": len(by_plan),
            "template_plan": len(by_group),
        }
        groups: list[dict[str, Any]] = []
        template_rows: list[dict[str, Any]] = []
        plan_rows: list[dict[str, Any]] = []
        totals = _metrics(_Counts())
    else:
        hidden = hidden_all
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
        "suppressed": filtered_suppressed,
        "suppression": {
            "minimum_compilations": MIN_GROUP_COMPILATIONS,
            "rule": (
                "Hide template/plan groups with fewer than 5 compilations; suppress all "
                "metrics when the filtered selection has fewer than 5 compilations."
            ),
            "filtered_suppressed": filtered_suppressed,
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
                "Catalog /Lang metadata when it matches a bounded BCP 47 tag; invalid or "
                "missing values count as missing."
            ),
            "failure_reason": "Allowlisted code only; never raw validator output or document text.",
            "compiler": "Persisted compile compiler, compiler version and engine fingerprint.",
        },
        "totals": totals,
        "groups": groups,
        "by_template": template_rows,
        "by_plan": plan_rows,
        "reconciliation": {
            "rows_scanned": len(rows),
            "rows_truncated": truncated,
            "joined_finalizations": overall.compilations,
            "missing_or_invalid_reports": overall.missing_reports,
            "invalid_records": overall.invalid_reports,
            "hidden_by_suppression": filtered_suppressed,
            "source": "compilations joined to durable finalizations",
        },
        "privacy": {
            "aggregate_only": True,
            "per_user_rows": False,
            "document_content_stored": False,
            "content_fields_read": [
                "compilation template/plan/compiler dimensions",
                "compilation creation timestamp",
                "compilation owner flag (cohort filter only)",
                "persisted accessibility report allowlisted fields",
                "template display label",
            ],
            "content_fields_excluded": [
                "PDF bytes and extracted PDF text",
                "LaTeX source",
                "document content and titles",
                "user, job, resume and document identifiers",
                "PDF/source content hashes and storage paths",
                "raw validator output",
                "per-document and per-user rows",
            ],
        },
        "notes": [
            "PDF accessibility metadata is experimental diagnostic telemetry, not a PDF/UA compliance claim.",
            "Tagged unknown means the catalog could not be inspected or the report is missing; it is distinct from tagged no and pdfua fail.",
            "PDF/UA pass/fail requires persisted veraPDF validator evidence from the compile; unvalidated compilations are never marked compliant.",
            "Language metadata is reported only when the catalog /Lang value matches a bounded BCP 47 tag.",
            "Only aggregate counts are returned; no PDF bytes, extracted text, LaTeX source, per-user rows or document identifiers are stored or returned.",
            "Template and plan groups with fewer than 5 compilations are suppressed; small filtered cohorts withhold all metrics.",
            f"Tracking issue: {ISSUE_URL}",
        ],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


__all__ = [
    "DISCLOSURE",
    "ISSUE_REFERENCE",
    "ISSUE_URL",
    "MIN_GROUP_COMPILATIONS",
    "pdf_accessibility_snapshot",
]
