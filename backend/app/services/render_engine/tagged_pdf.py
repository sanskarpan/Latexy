"""Pure planning/injection helpers for the opt-in tagged PDF pilot (#1288).

Tagged PDF output is intentionally narrow: only LuaLaTeX, only when the server
rollout flag is enabled, and only for untagged English sources. Every other
request falls back to the ordinary untagged compile with an allowlisted reason.
This module never claims PDF/UA compliance or ATS parsing benefits.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal, Mapping

# Fixed metadata: never interpolate user-controlled text into this line.
FIXED_DOCUMENT_METADATA = r"\DocumentMetadata{lang=en-US,pdfstandard=ua-2,tagging=on}"

TaggingStatus = Literal["not_requested", "applied", "fallback"]
ValidatorFlavour = Literal["ua1", "ua2"]

TAGGING_FALLBACK_REASONS: frozenset[str] = frozenset({
    "feature_disabled",
    "unsupported_compiler",
    "preview",
    "draft_mode",
    "auto_fit",
    "existing_document_metadata",
    "existing_tagpdf",
    "non_english_babel",
    "non_english_polyglossia",
    "preflight_failed",
    "untagged_output",
    "verification_failed",
})

TAGGING_FALLBACK_MESSAGES: dict[str, str] = {
    "feature_disabled": "Tagged PDF is disabled by the server rollout flag.",
    "unsupported_compiler": "Tagged PDF requires LuaLaTeX.",
    "preview": "Tagged PDF is not applied to preview compilations.",
    "draft_mode": "Tagged PDF is not applied to draft-mode compilations.",
    "auto_fit": "Tagged PDF is not applied to auto-fit compilations.",
    "existing_document_metadata": "The source already contains \\DocumentMetadata.",
    "existing_tagpdf": "The source already uses the tagpdf package or its setup command.",
    "non_english_babel": "The tagged PDF pilot supports English babel documents only.",
    "non_english_polyglossia": "The tagged PDF pilot supports English polyglossia documents only.",
    "preflight_failed": "Tagged PDF preflight compilation did not produce tagged output.",
    "untagged_output": "The compiled PDF did not prove tagged structure.",
    "verification_failed": "Tagged PDF status could not be verified.",
}


@dataclass(frozen=True)
class TaggingPlan:
    """Resolved tagging intent for one compilation request."""

    requested: bool = False
    apply: bool = False
    fallback_reason: str | None = None

    @property
    def applied(self) -> bool:
        return self.apply

    @property
    def tagging_status(self) -> TaggingStatus:
        if not self.requested:
            return "not_requested"
        return "applied" if self.apply else "fallback"

    def fallback(self, reason: str) -> "TaggingPlan":
        """Return a fail-closed fallback plan with a bounded reason."""

        safe_reason = reason if reason in TAGGING_FALLBACK_REASONS else "verification_failed"
        return TaggingPlan(requested=True, apply=False, fallback_reason=safe_reason)


_ENGLISH_LANGUAGE_NAMES = frozenset({
    "english",
    "american",
    "british",
    "ukenglish",
    "usenglish",
    "canadian",
    "australian",
    "newzealand",
    "en",
    "en-us",
    "en-gb",
})
_PACKAGE_RE = re.compile(
    r"\\(?:usepackage|RequirePackage)\s*(?:\[([^\]]*)\]\s*)?\{([^}]*)\}",
    re.DOTALL,
)
_DOCUMENT_METADATA_RE = re.compile(r"(?<!\\)\\DocumentMetadata(?![A-Za-z@])")
_TAGPDF_SETUP_RE = re.compile(r"(?<!\\)\\tagpdfsetup(?![A-Za-z@])")
_SELECT_LANGUAGE_RE = re.compile(r"(?<!\\)\\selectlanguage\s*\{([^}]*)\}")
_BABEL_PROVIDE_RE = re.compile(r"(?<!\\)\\babelprovide\s*(?:\[[^\]]*\]\s*)?\{([^}]*)\}")
_POLYGLOSSIA_LANGUAGE_RE = re.compile(
    r"(?<!\\)\\set(?:default|main|other)language\s*(?:\[[^\]]*\]\s*)?\{([^}]*)\}"
)
_BABEL_NON_LANGUAGE_OPTIONS = frozenset({"shorthands", "provide", "main", "babel", "hebrew", "math"})


def _strip_latex_comments(source: str) -> str:
    """Remove TeX comments while preserving escaped percent signs/newlines."""

    cleaned: list[str] = []
    for line in source.splitlines(keepends=True):
        backslashes = 0
        comment_at: int | None = None
        for index, char in enumerate(line):
            if char == "%" and backslashes % 2 == 0:
                comment_at = index
                break
            if char == "\\":
                backslashes += 1
            else:
                backslashes = 0
        if comment_at is None:
            cleaned.append(line)
        else:
            prefix = line[:comment_at]
            cleaned.append(prefix + ("\n" if line.endswith("\n") else ""))
    return "".join(cleaned)


def _has_document_metadata(source: str) -> bool:
    return bool(_DOCUMENT_METADATA_RE.search(_strip_latex_comments(source)))


def _has_tagpdf(source: str) -> bool:
    stripped = _strip_latex_comments(source)
    if _TAGPDF_SETUP_RE.search(stripped):
        return True
    for match in _PACKAGE_RE.finditer(stripped):
        packages = [name.strip() for name in match.group(2).split(",")]
        if "tagpdf" in packages:
            return True
    return False


def _babel_languages(stripped: str) -> list[str]:
    languages: list[str] = []
    for match in _PACKAGE_RE.finditer(stripped):
        packages = [name.strip() for name in match.group(2).split(",")]
        if "babel" not in packages:
            continue
        options = match.group(1) or ""
        for raw_option in options.split(","):
            option = raw_option.strip().lower()
            if not option:
                continue
            if "=" in option:
                key, value = option.split("=", 1)
                if key.strip() in {"main", "language"}:
                    languages.append(value.strip())
                continue
            if option in _BABEL_NON_LANGUAGE_OPTIONS:
                continue
            languages.append(option)
    for match in _SELECT_LANGUAGE_RE.finditer(stripped):
        languages.append(match.group(1).strip().lower())
    for match in _BABEL_PROVIDE_RE.finditer(stripped):
        languages.append(match.group(1).strip().lower())
    return [language for language in languages if language]


def _polyglossia_languages(stripped: str) -> list[str]:
    languages: list[str] = []
    for match in _PACKAGE_RE.finditer(stripped):
        packages = [name.strip() for name in match.group(2).split(",")]
        if "polyglossia" not in packages:
            continue
        options = match.group(1) or ""
        for raw_option in options.split(","):
            option = raw_option.strip().lower()
            if not option:
                continue
            if "=" in option:
                continue
            languages.append(option)
    for match in _POLYGLOSSIA_LANGUAGE_RE.finditer(stripped):
        languages.append(match.group(1).strip().lower())
    return [language for language in languages if language]


def _is_english_language(language: str) -> bool:
    return language.lower() in _ENGLISH_LANGUAGE_NAMES


def resolve_tagging_plan(
    *,
    requested: bool,
    enabled: bool,
    compiler: str,
    preview: bool = False,
    draft: bool = False,
    auto_fit: bool = False,
    source: str = "",
) -> TaggingPlan:
    """Resolve the fail-closed tagging plan for a single compile request."""

    if requested is not True:
        return TaggingPlan()
    if not enabled:
        return TaggingPlan(requested=True, fallback_reason="feature_disabled")
    if compiler != "lualatex":
        return TaggingPlan(requested=True, fallback_reason="unsupported_compiler")
    if preview:
        return TaggingPlan(requested=True, fallback_reason="preview")
    if draft:
        return TaggingPlan(requested=True, fallback_reason="draft_mode")
    if auto_fit:
        return TaggingPlan(requested=True, fallback_reason="auto_fit")

    text = source if isinstance(source, str) else ""
    stripped = _strip_latex_comments(text)
    if _DOCUMENT_METADATA_RE.search(stripped):
        return TaggingPlan(requested=True, fallback_reason="existing_document_metadata")
    if _has_tagpdf(text):
        return TaggingPlan(requested=True, fallback_reason="existing_tagpdf")

    babel_languages = _babel_languages(stripped)
    if babel_languages and not all(_is_english_language(item) for item in babel_languages):
        return TaggingPlan(requested=True, fallback_reason="non_english_babel")
    polyglossia_languages = _polyglossia_languages(stripped)
    if polyglossia_languages and not all(_is_english_language(item) for item in polyglossia_languages):
        return TaggingPlan(requested=True, fallback_reason="non_english_polyglossia")

    return TaggingPlan(requested=True, apply=True)


def inject_tagging_metadata(source: str) -> str:
    """Prepend the fixed PDF/UA-2 metadata line before ``\\documentclass``.

    Idempotent: a source that already contains a non-commented
    ``\\DocumentMetadata`` command is returned unchanged so a second call cannot
    duplicate the declaration. Commented mentions are not treated as presence.
    """

    if not isinstance(source, str):
        return source
    if _has_document_metadata(source):
        return source
    return FIXED_DOCUMENT_METADATA + "\n" + source


def inspection_kwargs_for_plan(plan: TaggingPlan | None) -> dict[str, Any]:
    """Translate a tagging plan into inspect/review keyword arguments."""

    if plan is None or not plan.requested:
        return {
            "flavour": "ua1",
            "tagging_status": "not_requested",
            "tagging_fallback_reason": None,
        }
    if plan.apply:
        return {
            "flavour": "ua2",
            "tagging_status": "applied",
            "tagging_fallback_reason": None,
        }
    reason = plan.fallback_reason
    if reason not in TAGGING_FALLBACK_REASONS:
        reason = "verification_failed"
    return {
        "flavour": "ua1",
        "tagging_status": "fallback",
        "tagging_fallback_reason": reason,
    }


def overlay_tagging_report(
    report: Mapping[str, Any] | None,
    plan: TaggingPlan | None,
) -> dict[str, Any]:
    """Fail-closed tagging overlay for an accessibility report.

    ``applied`` is reported only when the observed PDF proves both
    ``tagged=yes`` and ``structure_tree=present``. Otherwise the report becomes
    ``fallback`` with ``untagged_output``. A requested fallback keeps its
    allowlisted reason; an unrequested compile stays ``not_requested``.
    """

    result = dict(report or {})
    if plan is None or not plan.requested:
        result["tagging_status"] = "not_requested"
        result["tagging_fallback_reason"] = None
        return result
    if plan.apply:
        if result.get("tagged") == "yes" and result.get("structure_tree") == "present":
            result["tagging_status"] = "applied"
            result["tagging_fallback_reason"] = None
        else:
            result["tagging_status"] = "fallback"
            result["tagging_fallback_reason"] = "untagged_output"
        return result
    reason = plan.fallback_reason
    if reason not in TAGGING_FALLBACK_REASONS:
        reason = "verification_failed"
    result["tagging_status"] = "fallback"
    result["tagging_fallback_reason"] = reason
    return result


__all__ = [
    "FIXED_DOCUMENT_METADATA",
    "TAGGING_FALLBACK_MESSAGES",
    "TAGGING_FALLBACK_REASONS",
    "TaggingPlan",
    "TaggingStatus",
    "ValidatorFlavour",
    "inject_tagging_metadata",
    "inspection_kwargs_for_plan",
    "overlay_tagging_report",
    "resolve_tagging_plan",
]
