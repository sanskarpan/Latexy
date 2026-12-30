"""Stable, privacy-safe identifiers for every LLM prompt surface.

``llm_call_attempts`` and ``resume_optimization_stages`` persist only a bounded
``prompt_id`` / ``prompt_version`` pair, never prompt text, messages, document
content or model responses. This module is the single registry for those IDs so
telemetry can roll up prompt performance and compare versions without storing
content.

Dynamic stage keys (for example ``patches.3`` or ``refinement-support.0``) map
deterministically to one stable prompt ID; the numeric group index is never
part of the telemetry identity.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

PROMPT_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
PROMPT_VERSION_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,31}$")

UNKNOWN_PROMPT_ID = "unknown"
UNKNOWN_PROMPT_VERSION = "unknown"


@dataclass(frozen=True)
class PromptIdentity:
    prompt_id: str
    prompt_version: str


# Keep IDs and versions short, lowercase and explicit. Bumping a prompt's
# wording must bump its version here so comparisons remain meaningful.
RESUME_OPTIMIZATION = PromptIdentity("resume.optimization", "v1")
COVER_LETTER = PromptIdentity("cover_letter.generation", "v1")
COMPACT_OPTIMIZER = PromptIdentity("resume.compact_optimizer", "v1")
REQUIREMENTS_REFINEMENT = PromptIdentity("resume.requirements_refinement", "v2")
PATCH_GENERATION = PromptIdentity("resume.patch_generation", "v1")
SUPPORT_REVIEW = PromptIdentity("resume.support_review", "v1")
GLOBAL_REVIEW = PromptIdentity("resume.global_review", "v1")
REFINEMENT = PromptIdentity("resume.refinement", "v1")
REFINEMENT_SUPPORT_REVIEW = PromptIdentity("resume.refinement_support_review", "v1")
REFINEMENT_GLOBAL_REVIEW = PromptIdentity("resume.refinement_global_review", "v1")
BYOK_GENERATE = PromptIdentity("byok.generate", "v1")

# Feature-level prompt surfaces outside the resume optimizer / cover letter
# workers. New call sites must register here rather than logging unknown.
AI_BULLETS = PromptIdentity("ai.bullets", "v1")
AI_PHRASE_LIBRARY = PromptIdentity("ai.phrase_library", "v1")
AI_SUMMARY = PromptIdentity("ai.summary", "v1")
AI_BULLET_VARIANTS = PromptIdentity("ai.bullet_variants", "v1")
AI_LATEX_GENERATION = PromptIdentity("ai.latex_generation", "v1")
AI_TABLE_RECOGNITION = PromptIdentity("ai.table_recognition", "v1")
AI_MATH_GENERATION = PromptIdentity("ai.math_generation", "v1")
AI_MATH_TRANSCRIPTION = PromptIdentity("ai.math_transcription", "v1")
AI_REWRITE = PromptIdentity("ai.rewrite", "v1")
AI_DOCUMENT_ASSISTANT = PromptIdentity("ai.document_assistant", "v1")
AI_SYNONYMS = PromptIdentity("ai.synonyms", "v1")
AI_SALARY_ESTIMATE = PromptIdentity("ai.salary_estimate", "v1")
AI_TRANSLATE_RESUME = PromptIdentity("ai.translate_resume", "v1")
AI_REORDER_SECTIONS = PromptIdentity("ai.reorder_sections", "v1")
INTERVIEW_PREP_GENERATION = PromptIdentity("interview.prep_generation", "v1")
INTERVIEW_SIMULATION = PromptIdentity("interview.simulation", "v1")
OUTREACH_DRAFT = PromptIdentity("outreach.draft", "v1")
CAREER_PATH_ANALYSIS = PromptIdentity("career_path.analysis", "v1")
ERROR_EXPLAINER = PromptIdentity("error.explainer", "v1")
GITHUB_PROJECT_SUMMARY = PromptIdentity("projects.github_summary", "v1")
URL_PROJECT_EXTRACTION = PromptIdentity("projects.url_extraction", "v1")
ATS_DEEP_ANALYSIS = PromptIdentity("ats.deep_analysis", "v1")
DOCUMENT_CONVERSION = PromptIdentity("document.conversion", "v1")

PROMPT_REGISTRY: dict[str, PromptIdentity] = {
    prompt.prompt_id: prompt
    for prompt in (
        RESUME_OPTIMIZATION,
        COVER_LETTER,
        COMPACT_OPTIMIZER,
        REQUIREMENTS_REFINEMENT,
        PATCH_GENERATION,
        SUPPORT_REVIEW,
        GLOBAL_REVIEW,
        REFINEMENT,
        REFINEMENT_SUPPORT_REVIEW,
        REFINEMENT_GLOBAL_REVIEW,
        BYOK_GENERATE,
        AI_BULLETS,
        AI_PHRASE_LIBRARY,
        AI_SUMMARY,
        AI_BULLET_VARIANTS,
        AI_LATEX_GENERATION,
        AI_TABLE_RECOGNITION,
        AI_MATH_GENERATION,
        AI_MATH_TRANSCRIPTION,
        AI_REWRITE,
        AI_DOCUMENT_ASSISTANT,
        AI_SYNONYMS,
        AI_SALARY_ESTIMATE,
        AI_TRANSLATE_RESUME,
        AI_REORDER_SECTIONS,
        INTERVIEW_PREP_GENERATION,
        INTERVIEW_SIMULATION,
        OUTREACH_DRAFT,
        CAREER_PATH_ANALYSIS,
        ERROR_EXPLAINER,
        GITHUB_PROJECT_SUMMARY,
        URL_PROJECT_EXTRACTION,
        ATS_DEEP_ANALYSIS,
        DOCUMENT_CONVERSION,
    )
}

# Backwards-friendly aliases for callers that refer to prompt surfaces by
# feature name rather than registry name.
RESUME_OPTIMIZATION_PROMPT = RESUME_OPTIMIZATION
COVER_LETTER_PROMPT = COVER_LETTER
COMPACT_OPTIMIZER_PROMPT = COMPACT_OPTIMIZER


def normalize_prompt_id(value: object) -> str:
    """Return a bounded registered-style prompt ID or ``unknown``."""
    if not isinstance(value, str):
        return UNKNOWN_PROMPT_ID
    normalized = value.strip().lower()
    if not normalized or len(normalized) > 64:
        return UNKNOWN_PROMPT_ID
    if not PROMPT_ID_PATTERN.fullmatch(normalized):
        return UNKNOWN_PROMPT_ID
    return normalized


def normalize_prompt_version(value: object) -> str:
    """Return a bounded prompt version token or ``unknown``."""
    if not isinstance(value, str):
        return UNKNOWN_PROMPT_VERSION
    normalized = value.strip().lower()
    if not normalized or len(normalized) > 32:
        return UNKNOWN_PROMPT_VERSION
    if not PROMPT_VERSION_PATTERN.fullmatch(normalized):
        return UNKNOWN_PROMPT_VERSION
    return normalized


def normalize_prompt(
    prompt_id: object,
    prompt_version: object = None,
) -> PromptIdentity:
    """Normalize a caller-supplied prompt identity into the safe vocabulary."""
    normalized_id = normalize_prompt_id(prompt_id)
    normalized_version = normalize_prompt_version(prompt_version)
    return PromptIdentity(normalized_id, normalized_version)


def get_prompt_identity(prompt_id: str) -> PromptIdentity:
    """Look up a registered prompt by ID, falling back to bounded input."""
    normalized = normalize_prompt_id(prompt_id)
    return PROMPT_REGISTRY.get(normalized, PromptIdentity(normalized, UNKNOWN_PROMPT_VERSION))


def resolve_prompt_for_stage(stage_key: object) -> PromptIdentity:
    """Map a dynamic resume-engine stage key to a stable prompt identity.

    Unknown keys collapse to the bounded ``unknown`` identity instead of
    persisting arbitrary caller text.
    """
    if not isinstance(stage_key, str):
        return PromptIdentity(UNKNOWN_PROMPT_ID, UNKNOWN_PROMPT_VERSION)
    key = stage_key.strip().lower()
    if not key:
        return PromptIdentity(UNKNOWN_PROMPT_ID, UNKNOWN_PROMPT_VERSION)
    if key.startswith("requirements"):
        return REQUIREMENTS_REFINEMENT
    if key.startswith("support-review"):
        return SUPPORT_REVIEW
    if key.startswith("global-review"):
        return GLOBAL_REVIEW
    if key.startswith("refinement-support"):
        return REFINEMENT_SUPPORT_REVIEW
    if key.startswith("refinement-global"):
        return REFINEMENT_GLOBAL_REVIEW
    if key.startswith("refinement"):
        return REFINEMENT
    if key.startswith("patches"):
        return PATCH_GENERATION
    if key.startswith("compact"):
        return COMPACT_OPTIMIZER
    if key.startswith("cover_letter") or key.startswith("cover-letter"):
        return COVER_LETTER
    if key.startswith("resume_optimization") or key.startswith("optimization"):
        return RESUME_OPTIMIZATION
    if key.startswith("byok"):
        return BYOK_GENERATE
    return PromptIdentity(UNKNOWN_PROMPT_ID, UNKNOWN_PROMPT_VERSION)


# Concise alias used by instrumentation call sites.
prompt_for_stage = resolve_prompt_for_stage
