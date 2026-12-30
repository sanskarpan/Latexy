"""
LLM service for resume optimization using OpenAI.
"""

import asyncio
import json
import re
import time
from typing import Any, Dict, List, Optional

import tiktoken
from openai import AsyncOpenAI

from ..core.config import settings
from ..core.logging import get_logger
from ..core.observability import record_llm_call
from ..core.openai_origin import resolve_openai_base_url
from ..core.tracing import traced
from ..models.llm_schemas import (
    ATSScore,
    KeywordMatch,
    OptimizationChange,
    OptimizationRequest,
    OptimizationResponse,
)
from .llm_attempt_recording import (
    provider_type_for_base_url,
    record_llm_attempt_async_best_effort,
)
from .llm_error_taxonomy import (
    CLASS_AUTH,
    CLASS_UNKNOWN,
    ERROR_AUTH,
    PROVIDER_MAX_ATTEMPTS,
    PROVIDER_RETRY_BUDGET_SECONDS,
    ProviderFailure,
    classify_provider_exception,
    output_invalid_failure,
    retry_delay_seconds,
    telemetry_error_class,
)
from .llm_model_params import completion_parameter_kwargs
from .prompt_registry import RESUME_OPTIMIZATION

logger = get_logger(__name__)

# Delimiter format emitted by _create_optimization_prompt. The LLM wraps the
# optimized document in <<<LATEX>>>...<<<END_LATEX>>> and the change list in
# <<<CHANGES>>>...<<<END_CHANGES>>>. Kept in sync with the orchestrator and
# cover-letter worker, which stream the same format.
_OPT_LATEX_RE = re.compile(r"<<<LATEX>>>(.*?)<<<END_LATEX>>>", re.DOTALL)
_OPT_CHANGES_RE = re.compile(r"<<<CHANGES>>>(.*?)<<<END_CHANGES>>>", re.DOTALL)


def parse_delimited_optimization(text: str, fallback_latex: str) -> tuple[str, list[dict]]:
    """Extract optimized LaTeX and the changes list from delimiter-formatted LLM output.

    Returns (optimized_latex, changes). Falls back to ``fallback_latex`` and an empty
    change list when the markers are absent, so a malformed response never silently
    returns the *unmodified* input as if it were optimized without a warning upstream.
    """
    latex_match = _OPT_LATEX_RE.search(text or "")
    optimized_latex = latex_match.group(1).strip() if latex_match else fallback_latex

    changes: list[dict] = []
    changes_match = _OPT_CHANGES_RE.search(text or "")
    if changes_match:
        raw = changes_match.group(1).strip()
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                changes = [c for c in parsed if isinstance(c, dict)]
        except (json.JSONDecodeError, ValueError):
            changes = []
    return optimized_latex, changes


class LLMService:
    """Service for LLM-powered resume optimization."""

    def __init__(self):
        """Initialize the LLM service."""
        self.client = None
        if settings.OPENAI_API_KEY:
            # Own the retry policy here; the SDK's default retries would
            # multiply it and hide the real provider attempt count.
            self.client = AsyncOpenAI(
                api_key=settings.OPENAI_API_KEY,
                base_url=resolve_openai_base_url(settings.OPENAI_API_KEY, platform_key=True),
                timeout=60.0,
                max_retries=0,
            )
        self.encoding = self._load_tokenizer()

    def _load_tokenizer(self):
        """Load tokenizer with an offline-safe fallback for local/test environments."""
        try:
            return tiktoken.encoding_for_model("gpt-4")
        except Exception as exc:
            logger.warning("Failed to load tiktoken model encoding, using fallback tokenizer", extra={"error_type": type(exc).__name__})

            class _FallbackEncoding:
                @staticmethod
                def encode(text: str):
                    # Approximate tokenization fallback (whitespace split).
                    return text.split()

            return _FallbackEncoding()

    def is_available(self) -> bool:
        """Check if LLM service is available."""
        return self.client is not None and bool(settings.OPENAI_API_KEY)

    def count_tokens(self, text: str) -> int:
        """Count tokens in text."""
        return len(self.encoding.encode(text))

    def extract_keywords_from_job_description(self, job_description: Optional[str]) -> List[str]:
        """Extract relevant keywords from job description."""
        if not job_description:
            return []
        # Simple keyword extraction - can be enhanced with NLP libraries
        text = job_description

        # Common technical keywords patterns
        patterns = [
            r'\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*\b',  # Capitalized terms
            r'\b\w+(?:\.\w+)+\b',  # Technologies like React.js, Node.js
            r'\b\w{2,}\b'  # General words 2+ characters
        ]

        # Keep source order across processes: set iteration previously changed
        # the capped keyword context for identical job descriptions. Scan the
        # original text so capitalized-term extraction can actually match.
        keywords = dict.fromkeys(
            match.casefold() for pattern in patterns for match in re.findall(pattern, text)
        )

        # Filter out common words
        common_words = {
            'the', 'and', 'or', 'but', 'in', 'on', 'at', 'to', 'for', 'of', 'with',
            'by', 'from', 'up', 'about', 'into', 'through', 'during', 'before',
            'after', 'above', 'below', 'between', 'among', 'this', 'that', 'these',
            'those', 'is', 'are', 'was', 'were', 'be', 'been', 'being', 'have',
            'has', 'had', 'do', 'does', 'did', 'will', 'would', 'could', 'should'
        }

        return [kw for kw in keywords if kw.lower() not in common_words and len(kw) > 2][:50]

    def analyze_keyword_matches(self, latex_content: str, keywords: List[str]) -> List[KeywordMatch]:
        """Analyze which keywords are present in the resume."""
        matches = []
        content_lower = latex_content.lower()

        for keyword in keywords:
            found = keyword.lower() in content_lower
            relevance_score = 0.8 if found else 0.2  # Simple scoring

            matches.append(KeywordMatch(
                keyword=keyword,
                relevance_score=relevance_score,
                found_in_resume=found,
                suggested_context=None if found else f"Consider adding '{keyword}' to relevant sections"
            ))

        return sorted(matches, key=lambda x: x.relevance_score, reverse=True)

    def calculate_ats_score(self, latex_content: str, keyword_matches: List[KeywordMatch]) -> ATSScore:
        """Calculate ATS compatibility score."""
        # Keyword score
        total_keywords = len(keyword_matches)
        found_keywords = sum(1 for match in keyword_matches if match.found_in_resume)
        keyword_score = (found_keywords / total_keywords * 100) if total_keywords > 0 else 0

        # Format score (basic LaTeX structure checks)
        format_checks = [
            r'\\section\*?\{[^}]+\}' in latex_content,  # Has sections
            r'\\begin\{itemize\}' in latex_content or r'\\begin\{enumerate\}' in latex_content,  # Has lists
            r'\\textbf\{[^}]+\}' in latex_content,  # Has bold text
            len(latex_content.split('\n')) > 10,  # Reasonable length
        ]
        format_score = sum(format_checks) / len(format_checks) * 100

        # Content score (basic content quality checks)
        content_checks = [
            len(latex_content) > 500,  # Minimum content length
            'experience' in latex_content.lower(),  # Has experience section
            'education' in latex_content.lower(),  # Has education section
            'skills' in latex_content.lower(),  # Has skills section
        ]
        content_score = sum(content_checks) / len(content_checks) * 100

        # Overall score
        overall_score = (keyword_score * 0.4 + format_score * 0.3 + content_score * 0.3)

        recommendations = []
        if keyword_score < 60:
            recommendations.append("Add more relevant keywords from the job description")
        if format_score < 80:
            recommendations.append("Improve document structure with clear sections and formatting")
        if content_score < 70:
            recommendations.append("Ensure all major resume sections are present and well-developed")

        return ATSScore(
            overall_score=overall_score,
            keyword_score=keyword_score,
            format_score=format_score,
            content_score=content_score,
            recommendations=recommendations
        )

    def _failure_response(
        self,
        request: OptimizationRequest,
        failure: ProviderFailure,
        *,
        start_time: float,
        message: Optional[str] = None,
    ) -> OptimizationResponse:
        """Return one typed failure envelope for the direct optimize path."""
        optimization_time = time.time() - start_time
        record_llm_call(
            "openai",
            settings.OPENAI_MODEL,
            "error",
            total_seconds=optimization_time,
        )
        return OptimizationResponse(
            success=False,
            original_latex=request.latex_content,
            job_description=request.job_description,
            error_message=message or failure.message,
            error_code=failure.error_code,
            error_class=failure.error_class,
            retryable=failure.retryable,
            optimization_time=optimization_time,
        )

    async def optimize_resume(self, request: OptimizationRequest) -> OptimizationResponse:
        """Optimize resume using LLM."""
        start_time = time.time()

        if not self.is_available():
            # Typed even though the HTTP route rejects this earlier: the service
            # is also called from /optimize-and-compile and tests, and callers
            # must never receive an untyped failure.
            return self._failure_response(
                request,
                ProviderFailure(
                    error_class=CLASS_AUTH,
                    error_code=ERROR_AUTH,
                    message="OpenAI API key not configured",
                    retryable=False,
                ),
                start_time=start_time,
            )

        try:
            # Extract keywords from job description
            keywords = self.extract_keywords_from_job_description(request.job_description)
            keyword_matches = self.analyze_keyword_matches(request.latex_content, keywords)

            # Calculate initial ATS score
            self.calculate_ats_score(request.latex_content, keyword_matches)

            # Create optimization prompt (timed separately so slow-prompt vs
            # slow-provider is distinguishable in metrics/traces).
            _t_prompt = time.perf_counter()
            with traced("llm.prompt_build", model=settings.OPENAI_MODEL):
                prompt = self._create_optimization_prompt(
                    request.latex_content,
                    request.job_description,
                    keywords,
                    request.optimization_level
                )
                self.count_tokens(prompt)
            prompt_build_seconds = time.perf_counter() - _t_prompt

            # Call OpenAI API. Deterministic 4xx responses fail immediately;
            # only transient 408/429/5xx, timeout and connection failures are
            # retried with a bounded, jittered delay.
            _t_call = time.perf_counter()
            provider_failure: Optional[ProviderFailure] = None
            response = None
            retry_deadline = time.monotonic() + PROVIDER_RETRY_BUDGET_SECONDS
            requested_model = settings.OPENAI_MODEL
            platform_base_url = resolve_openai_base_url(settings.OPENAI_API_KEY, platform_key=True)
            actual_provider = provider_type_for_base_url(platform_base_url, default="openai")
            # The platform key is intentionally routed to the configured
            # provider (for example Gemini via OPENAI_BASE_URL); requested
            # provider must reflect that configured choice, not literal openai,
            # or every normal call is misreported as a fallback.
            requested_provider = actual_provider
            fallback_reason = (
                "model_override" if requested_model != settings.OPENAI_MODEL else "none"
            )
            telemetry_identity = {
                "provider": actual_provider,
                "model": settings.OPENAI_MODEL,
                "requested_provider": requested_provider,
                "requested_model": requested_model,
                "fallback_reason": fallback_reason,
                "prompt_id": RESUME_OPTIMIZATION.prompt_id,
                "prompt_version": RESUME_OPTIMIZATION.prompt_version,
            }
            last_attempt_started: Optional[float] = None
            last_attempt_number = 1
            provider_call_succeeded = False

            async def _record_attempt(
                *,
                status: str,
                error_class: Optional[str] = None,
                retry_reason: Optional[str] = None,
                input_tokens: Optional[int] = None,
                output_tokens: Optional[int] = None,
                exc: Optional[BaseException] = None,
            ) -> None:
                nonlocal last_attempt_started
                if last_attempt_started is None:
                    return
                await record_llm_attempt_async_best_effort(
                    **telemetry_identity,
                    feature="resume_optimization",
                    plan="unknown",
                    attempt_number=last_attempt_number,
                    status=status,
                    retry_reason=retry_reason,
                    error_class=error_class,
                    latency_ms=(time.perf_counter() - last_attempt_started) * 1000,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    exc=exc,
                )
                last_attempt_started = None

            for attempt in range(1, PROVIDER_MAX_ATTEMPTS + 1):
                last_attempt_number = attempt
                last_attempt_started = time.perf_counter()
                try:
                    with traced(
                        "llm.provider_call",
                        model=settings.OPENAI_MODEL,
                        provider="openai",
                        attempt=attempt,
                    ):
                        response = await self.client.chat.completions.create(
                            model=settings.OPENAI_MODEL,
                            messages=[
                                {
                                    "role": "system",
                                    "content": "You are an expert resume optimizer specializing in ATS-friendly LaTeX resumes. You help job seekers optimize their resumes for specific job descriptions while maintaining professional formatting."
                                },
                                {
                                    "role": "user",
                                    "content": prompt
                                }
                            ],
                            **completion_parameter_kwargs(
                                settings.OPENAI_MODEL,
                                max_tokens=settings.OPENAI_MAX_TOKENS,
                                temperature=settings.OPENAI_TEMPERATURE,
                            ),
                        )
                    provider_failure = None
                    break
                except Exception as exc:
                    provider_failure = classify_provider_exception(exc)
                    logger.warning(
                        "Resume optimization provider attempt %s/%s failed (%s)",
                        attempt,
                        PROVIDER_MAX_ATTEMPTS,
                        provider_failure.error_class,
                        extra={"provider_status": provider_failure.status_code},
                    )
                    will_retry = (
                        provider_failure.retryable
                        and attempt < PROVIDER_MAX_ATTEMPTS
                        and time.monotonic() < retry_deadline
                    )
                    telemetry_class = telemetry_error_class(provider_failure.error_class)
                    await _record_attempt(
                        status="timeout" if provider_failure.error_class == "timeout" else "error",
                        error_class=telemetry_class,
                        retry_reason=telemetry_class if will_retry else "none",
                    )
                    if will_retry:
                        await asyncio.sleep(retry_delay_seconds(attempt, provider_failure))
                        continue
                    break
            provider_call_seconds = time.perf_counter() - _t_call

            if provider_failure is not None:
                return self._failure_response(
                    request,
                    provider_failure,
                    start_time=start_time,
                )
            provider_call_succeeded = True

            # Parse the delimiter-formatted response (matches _create_optimization_prompt).
            # A provider that returns empty text or omits the markers must fail
            # with a typed output error: silently returning the unmodified input
            # as a "successful" optimization misleads the user and hides a
            # broken provider path (the worker already treats this as failure).
            choices = getattr(response, "choices", None) or []
            message = getattr(choices[0], "message", None) if choices else None
            raw_content = getattr(message, "content", None)
            if not isinstance(raw_content, str) or not raw_content.strip():
                await _record_attempt(
                    status="error",
                    error_class="invalid_response",
                    retry_reason="none",
                )
                return self._failure_response(
                    request,
                    output_invalid_failure(
                        "The AI provider returned an empty optimization result. Please try again."
                    ),
                    start_time=start_time,
                )

            optimized_latex, raw_changes = parse_delimited_optimization(
                raw_content, request.latex_content
            )
            if "<<<LATEX>>>" not in raw_content or not optimized_latex.strip():
                await _record_attempt(
                    status="error",
                    error_class="invalid_response",
                    retry_reason="none",
                )
                return self._failure_response(
                    request,
                    output_invalid_failure(),
                    start_time=start_time,
                )
            changes_made = self._parse_changes(raw_changes)
            result = {}

            # Recalculate ATS score for optimized version
            optimized_keyword_matches = self.analyze_keyword_matches(optimized_latex, keywords)
            optimized_ats_score = self.calculate_ats_score(optimized_latex, optimized_keyword_matches)

            # Usage is optional on OpenAI-compatible endpoints. Never let a
            # missing usage object turn a real artifact into an unknown error.
            usage = getattr(response, "usage", None)
            total_tokens = int(getattr(usage, "total_tokens", 0) or 0)
            if total_tokens <= 0:
                total_tokens = self.count_tokens(raw_content)
            prompt_tokens = getattr(usage, "prompt_tokens", None)
            completion_tokens = getattr(usage, "completion_tokens", None)
            await _record_attempt(
                status="success",
                retry_reason="none",
                input_tokens=prompt_tokens if isinstance(prompt_tokens, int) and not isinstance(prompt_tokens, bool) else None,
                output_tokens=completion_tokens if isinstance(completion_tokens, int) and not isinstance(completion_tokens, bool) else None,
            )

            optimization_time = time.time() - start_time

            record_llm_call(
                "openai", settings.OPENAI_MODEL, "success",
                total_seconds=optimization_time,
                prompt_build_seconds=prompt_build_seconds,
                provider_call_seconds=provider_call_seconds,
                prompt_tokens=getattr(usage, "prompt_tokens", None),
                completion_tokens=getattr(usage, "completion_tokens", None),
                total_tokens=total_tokens,
            )
            logger.info(f"Resume optimization completed in {optimization_time:.2f}s using {total_tokens} tokens")

            return OptimizationResponse(
                success=True,
                optimized_latex=optimized_latex,
                original_latex=request.latex_content,
                job_description=request.job_description,
                keywords_found=optimized_keyword_matches,
                changes_made=changes_made,
                ats_score=optimized_ats_score,
                optimization_time=optimization_time,
                tokens_used=total_tokens,
                model_used=settings.OPENAI_MODEL,
                warnings=result.get('warnings', [])
            )

        except Exception as e:
            failure = classify_provider_exception(e)
            logger.error(
                "Error during resume optimization",
                extra={"error_type": type(e).__name__, "error_class": failure.error_class},
            )
            try:
                if (
                    "provider_call_succeeded" in locals()
                    and provider_call_succeeded
                    and "last_attempt_started" in locals()
                    and last_attempt_started is not None
                ):
                    await _record_attempt(
                        status="timeout" if failure.error_class == "timeout" else "error",
                        error_class=telemetry_error_class(failure.error_class),
                        retry_reason="none",
                        exc=e,
                    )
            except Exception:
                pass
            return self._failure_response(
                request,
                failure,
                start_time=start_time,
                message=(
                    "Resume optimization failed unexpectedly"
                    if failure.error_class == CLASS_UNKNOWN
                    else None
                ),
            )

    def _create_optimization_prompt(
        self,
        latex_content: str,
        job_description: Optional[str],
        keywords: List[str],
        optimization_level: str,
        target_sections: Optional[List[str]] = None,
        custom_instructions: Optional[str] = None,
        industry: Optional[str] = None,
        seniority: Optional[str] = None,
        tone: Optional[str] = None,
        emphasize: Optional[List[str]] = None,
        downplay: Optional[List[str]] = None,
    ) -> str:
        """Create optimization prompt for LLM using delimiter output format.

        The guided-intake fields (industry/seniority/tone/emphasize/downplay)
        are the user's explicit direction — they are injected verbatim so the
        model tailors to what the user actually asked for, not just the ATS
        heuristics. See docs/prd/2026-08-02-input-driven-optimization.md.
        """

        level_instructions = {
            "conservative": "Make minimal changes, only fixing obvious issues and improving clarity where clearly beneficial.",
            "balanced": "Make moderate improvements to content and structure while maintaining the original style.",
            "aggressive": "Significantly restructure and enhance the resume to maximize ATS compatibility and professional impact."
        }

        if job_description:
            jd_section = f"""JOB DESCRIPTION (optimize specifically for this role):
{job_description}

KEY REQUIREMENTS:
1. Maintain valid LaTeX syntax
2. Keep the professional formatting and structure
3. Incorporate relevant keywords naturally: {', '.join(keywords[:20]) if keywords else 'none extracted'}
4. Improve ATS compatibility for this specific role
5. Enhance content relevance to the job description"""
        else:
            jd_section = """No job description provided — perform general optimization.

KEY REQUIREMENTS:
1. Maintain valid LaTeX syntax
2. Improve clarity, impact, and professional tone of bullet points
3. Strengthen action verbs and quantify achievements where possible
4. Improve ATS compatibility for general job applications
5. Ensure consistent formatting and structure throughout"""

        section_constraint = ""
        if target_sections:
            section_list = ", ".join(target_sections)
            section_constraint = (
                f"\n\nIMPORTANT: Only modify these sections: {section_list}. "
                "Keep ALL other sections byte-for-byte identical to the original."
            )

        user_constraint = ""
        if custom_instructions:
            user_constraint = f"\n\nUser instructions: {custom_instructions}"

        # Guided-intake direction: the user's explicit answers, honoured over the
        # generic ATS defaults. Each line is only added when the user provided it.
        direction_lines = []
        if industry:
            direction_lines.append(
                f"- Target industry: {industry}. Use its conventions, terminology, and expected emphasis."
            )
        if seniority:
            direction_lines.append(
                f"- Seniority level: {seniority}. Calibrate scope, ownership, and leadership language accordingly."
            )
        if tone:
            direction_lines.append(
                f"- Voice/tone: {tone}. Match this consistently across bullets."
            )
        if emphasize:
            direction_lines.append(
                f"- Emphasize these (make them prominent and impactful): {', '.join(emphasize)}."
            )
        if downplay:
            direction_lines.append(
                f"- De-emphasize / keep brief (do NOT remove, just reduce prominence): {', '.join(downplay)}."
            )
        direction_block = ""
        if direction_lines:
            direction_block = (
                "\n\nUSER DIRECTION (respect these explicit choices above generic heuristics):\n"
                + "\n".join(direction_lines)
            )

        return f"""Please optimize the following LaTeX resume.

OPTIMIZATION LEVEL: {optimization_level}
INSTRUCTIONS: {level_instructions.get(optimization_level, level_instructions['balanced'])}

{jd_section}{section_constraint}{user_constraint}{direction_block}

CURRENT LATEX RESUME:
{latex_content}

IMPORTANT: Ensure the optimized LaTeX is complete and compilable. Do not truncate sections or leave incomplete commands.

Respond in this exact format with no other text outside these markers:
<<<LATEX>>>
[Complete optimized LaTeX document here]
<<<END_LATEX>>>
<<<CHANGES>>>
[JSON array: [{{"section":"...","change_type":"added|modified|removed","reason":"..."}}]]
<<<END_CHANGES>>>
"""

    def _parse_changes(self, changes_data: List[Dict[str, Any]]) -> List[OptimizationChange]:
        """Parse changes from LLM response."""
        changes = []
        for change_data in changes_data:
            try:
                change = OptimizationChange(
                    section=change_data.get('section', 'Unknown'),
                    change_type=change_data.get('change_type', 'modified'),
                    original_text=change_data.get('original_text'),
                    new_text=change_data.get('new_text'),
                    reason=change_data.get('reason', 'No reason provided')
                )
                changes.append(change)
            except Exception as e:
                logger.warning("Failed to parse change", extra={"error_type": type(e).__name__})
                continue
        return changes


# Global service instance
llm_service = LLMService()
