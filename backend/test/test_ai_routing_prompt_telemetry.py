"""Routing, fallback and prompt-version instrumentation contracts (#2094/#2096)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import llm_attempt_recording as recording
from app.services import llm_provider_service as provider_service
from app.services import llm_service as llm_module
from app.services import prompt_registry
from app.services.llm_attempt_recording import (
    FALLBACK_REASONS,
    build_attempt,
    classify_fallback_reason,
    models_match,
    normalize_model_family,
    normalize_provider_key,
    provider_type_for_base_url,
    record_llm_attempt_async_best_effort,
)
from app.services.llm_provider_service import (
    BaseLLMProvider,
    LLMRequest,
    LLMResponse,
    MultiProviderLLMService,
    ProviderCapabilities,
)
from app.services.prompt_registry import PromptIdentity

SECRET_ERROR = "customer prompt latex secret marker 2094 token sk-secret"


def test_migration_0121_shape_chain_and_safe_defaults():
    path = Path(__file__).parents[1] / "alembic" / "versions" / "0121_ai_routing_prompt_telemetry.py"
    spec = importlib.util.spec_from_file_location("ai_routing_prompt_telemetry_migration", path)
    migration = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(migration)
    assert migration.revision == "0121_ai_routing_prompt_telemetry"
    assert migration.down_revision == "0120_feature_voting"
    source = path.read_text(encoding="utf-8")
    for token in (
        "requested_provider",
        "requested_model",
        "fallback_reason",
        "prompt_id",
        "prompt_version",
        "input_tokens",
        "output_tokens",
        "cost_usd",
        "ck_llm_call_attempts_fallback_reason",
        "idx_llm_attempts_fallback_occurred",
        "idx_llm_attempts_requested_provider_occurred",
        "resume_optimization_stages",
    ):
        assert token in source
    for reason in FALLBACK_REASONS:
        assert f'"{reason}"' in source or f"'{reason}'" in source
    # Additive only: existing rows keep safe server defaults.
    assert 'server_default="none"' in source
    assert source.count('server_default="unknown"') >= 4
    assert "drop_column" in source and "drop_index" in source
    assert "sa.Numeric(12, 6)" in source or "Numeric(12, 6)" in source

    from app.database.models import LLMCallAttempt, ResumeOptimizationStage

    llm_columns = LLMCallAttempt.__table__.columns
    for name in (
        "requested_provider",
        "requested_model",
        "fallback_reason",
        "prompt_id",
        "prompt_version",
        "input_tokens",
        "output_tokens",
        "cost_usd",
    ):
        assert name in llm_columns
    assert llm_columns["requested_provider"].nullable is True
    assert llm_columns["fallback_reason"].nullable is False
    assert llm_columns["prompt_id"].nullable is False
    assert llm_columns["prompt_version"].nullable is False
    assert llm_columns["cost_usd"].nullable is True
    stage_columns = ResumeOptimizationStage.__table__.columns
    assert stage_columns["prompt_id"].nullable is False
    assert stage_columns["prompt_version"].nullable is False


class TestPromptRegistry:
    def test_stable_ids_and_dynamic_stage_mapping(self):
        assert prompt_registry.prompt_for_stage("requirements.semantic.v2") == (
            prompt_registry.REQUIREMENTS_REFINEMENT
        )
        assert prompt_registry.prompt_for_stage("patches.0") == prompt_registry.prompt_for_stage(
            "patches.7"
        )
        assert prompt_registry.prompt_for_stage("patches.0").prompt_id == "resume.patch_generation"
        assert prompt_registry.prompt_for_stage("support-review.4") == prompt_registry.SUPPORT_REVIEW
        assert prompt_registry.prompt_for_stage("global-review") == prompt_registry.GLOBAL_REVIEW
        assert prompt_registry.prompt_for_stage("refinement.0") == prompt_registry.REFINEMENT
        assert (
            prompt_registry.prompt_for_stage("refinement-support.2")
            == prompt_registry.REFINEMENT_SUPPORT_REVIEW
        )
        assert (
            prompt_registry.prompt_for_stage("refinement-global.1")
            == prompt_registry.REFINEMENT_GLOBAL_REVIEW
        )
        assert prompt_registry.RESUME_OPTIMIZATION.prompt_id == "resume.optimization"
        assert prompt_registry.COVER_LETTER.prompt_id == "cover_letter.generation"
        assert prompt_registry.COMPACT_OPTIMIZER.prompt_id == "resume.compact_optimizer"
        # Every registered prompt surface must have a valid stable identity.
        for prompt in prompt_registry.PROMPT_REGISTRY.values():
            assert prompt_registry.normalize_prompt_id(prompt.prompt_id) == prompt.prompt_id
            assert prompt_registry.normalize_prompt_version(prompt.prompt_version) == prompt.prompt_version

    def test_registry_covers_all_feature_call_sites(self):
        expected = {
            "ai.bullets",
            "ai.phrase_library",
            "ai.summary",
            "ai.bullet_variants",
            "ai.latex_generation",
            "ai.table_recognition",
            "ai.math_generation",
            "ai.math_transcription",
            "ai.rewrite",
            "ai.document_assistant",
            "ai.synonyms",
            "ai.salary_estimate",
            "ai.translate_resume",
            "ai.reorder_sections",
            "interview.prep_generation",
            "interview.simulation",
            "outreach.draft",
            "career_path.analysis",
            "error.explainer",
            "projects.github_summary",
            "projects.url_extraction",
            "ats.deep_analysis",
            "document.conversion",
        }
        assert expected.issubset(prompt_registry.PROMPT_REGISTRY)

    @pytest.mark.parametrize(
        "raw",
        ["not valid with spaces", "A" * 100, "prompt text with \n newline", "<script>", 123, None],
    )
    def test_ids_are_bounded_and_regex_validated(self, raw):
        normalized = prompt_registry.normalize_prompt_id(raw)
        assert normalized == "unknown"
        version = prompt_registry.normalize_prompt_version(raw)
        assert version == "unknown"

    def test_valid_prompt_identity_normalizes_bounded(self):
        assert prompt_registry.normalize_prompt("Resume.Optimization", " V1 ") == PromptIdentity(
            "resume.optimization", "v1"
        )
        assert prompt_registry.resolve_prompt_for_stage("arbitrary dynamic key") == PromptIdentity(
            "unknown", "unknown"
        )


class TestRecorderNormalization:
    def test_defaults_and_safe_new_fields(self):
        payload = build_attempt(
            provider="openai",
            model="gpt-4o-mini",
            feature="resume_optimization",
            plan="pro",
            prompt_id="resume.optimization",
            prompt_version="v1",
            input_tokens=100,
            output_tokens=40,
            cost_usd=0.000123456,
        )
        assert payload["requested_provider"] is None
        assert payload["requested_model"] is None
        assert payload["fallback_reason"] == "none"
        assert payload["prompt_id"] == "resume.optimization"
        assert payload["prompt_version"] == "v1"
        assert payload["input_tokens"] == 100
        assert payload["output_tokens"] == 40
        assert payload["cost_usd"] == 0.000123

    def test_mismatch_forces_non_none_fallback_reason(self):
        for field, value in (
            ("requested_provider", "anthropic"),
            ("requested_model", "other-model"),
        ):
            kwargs = dict(
                provider="openai",
                model="gpt-4o-mini",
                feature="f",
                plan="pro",
                requested_provider="openai",
                requested_model="gpt-4o-mini",
            )
            kwargs[field] = value
            assert build_attempt(**kwargs)["fallback_reason"] == "unknown"
            assert (
                build_attempt(**kwargs, fallback_reason="rate_limit")["fallback_reason"]
                == "rate_limit"
            )
        assert (
            build_attempt(
                provider="openai",
                model="gpt-4o-mini",
                feature="f",
                plan="pro",
                requested_provider="openai",
                requested_model="gpt-4o-mini",
            )["fallback_reason"]
            == "none"
        )

    @pytest.mark.parametrize(
        ("requested", "actual"),
        [
            ("gpt-4o-mini", "gpt-4o-mini-2024-07-18"),
            ("gpt-4o", "gpt-4o-2024-08-06"),
            ("gpt-4", "gpt-4-0613"),
            ("gpt-3.5-turbo", "gpt-3.5-turbo-0125"),
            ("claude-haiku-4-5", "claude-haiku-4-5-20251001"),
            ("gemini-2.0-flash", "gemini-2.0-flash-001"),
            ("openai/gpt-4o-mini", "gpt-4o-mini-2024-07-18"),
        ],
    )
    def test_dated_model_snapshots_are_not_model_override(self, requested, actual):
        assert normalize_model_family(actual) == normalize_model_family(requested)
        assert models_match(requested, actual) is True
        payload = build_attempt(
            provider="openai",
            model=actual,
            feature="f",
            plan="pro",
            requested_provider="openai",
            requested_model=requested,
            fallback_reason="none",
        )
        assert payload["fallback_reason"] == "none"
        assert payload["model"] == actual

    def test_materially_different_model_family_is_still_override(self):
        for requested, actual in (
            ("gpt-4o-mini", "gpt-4o"),
            ("gpt-4o", "gpt-4-turbo"),
            ("claude-3-5-sonnet", "claude-3-5-haiku"),
        ):
            assert models_match(requested, actual) is False
            payload = build_attempt(
                provider="openai",
                model=actual,
                feature="f",
                plan="pro",
                requested_provider="openai",
                requested_model=requested,
                fallback_reason="none",
            )
            assert payload["fallback_reason"] == "unknown"

    def test_invalid_fallback_prompt_tokens_and_cost_are_sanitized(self):
        payload = build_attempt(
            provider="openai",
            model="m",
            feature="f",
            plan="pro",
            fallback_reason="arbitrary raw provider error text",
            prompt_id=SECRET_ERROR,
            prompt_version=SECRET_ERROR,
            input_tokens=-1,
            output_tokens="100",
            cost_usd=float("inf"),
            exc=RuntimeError(SECRET_ERROR),
        )
        assert payload["fallback_reason"] == "none"
        assert payload["prompt_id"] == "unknown"
        assert payload["prompt_version"] == "unknown"
        assert payload["input_tokens"] is None
        assert payload["output_tokens"] is None
        assert payload["cost_usd"] is None
        serialized = json.dumps(payload)
        assert SECRET_ERROR not in serialized
        assert "sk-secret" not in serialized
        assert payload["error_class"] == "provider_error"

    def test_provider_key_user_id_is_never_stored(self):
        assert normalize_provider_key("openai_123e4567-e89b-12d3-a456-426614174000") == "openai"
        assert normalize_provider_key("anthropic_userA") == "anthropic"
        assert normalize_provider_key("openai_default") == "openai"
        assert normalize_provider_key("openai_compatible") == "openai_compatible"
        payload = build_attempt(
            provider="openai_123e4567-e89b-12d3-a456-426614174000",
            model="m",
            feature="f",
            plan="pro",
            requested_provider="openrouter_user-secret-id",
        )
        assert payload["provider"] == "openai"
        assert payload["requested_provider"] == "openrouter"
        assert "secret-id" not in json.dumps(payload)

    def test_fallback_reason_classification_allowlist(self):
        assert classify_fallback_reason(TimeoutError("secret")) == "timeout"
        assert classify_fallback_reason(RuntimeError("secret")) == "provider_error"
        assert classify_fallback_reason(None) == "none"

        class RateLimitError(Exception):
            pass

        assert classify_fallback_reason(RateLimitError("secret")) == "rate_limit"
        assert provider_type_for_base_url("https://api.openai.com/v1") == "openai"
        assert provider_type_for_base_url("https://generativelanguage.googleapis.com/v1beta") == "gemini"
        assert provider_type_for_base_url("https://platform.invalid/v1") == "openai_compatible"

    @pytest.mark.asyncio
    async def test_async_best_effort_writes_inside_running_loop(self, monkeypatch):
        captured = []

        async def fake_write(payload):
            captured.append(payload)

        monkeypatch.setattr(recording, "_write_best_effort", fake_write)
        await record_llm_attempt_async_best_effort(
            provider="openai",
            model="gpt-4o-mini",
            feature="resume_optimization",
            plan="pro",
            status="success",
            prompt_id="resume.optimization",
            prompt_version="v1",
        )
        assert len(captured) == 1
        assert captured[0]["provider"] == "openai"
        assert captured[0]["prompt_id"] == "resume.optimization"

    @pytest.mark.asyncio
    async def test_async_best_effort_swallows_write_errors(self, monkeypatch):
        async def failing_write(payload):
            raise RuntimeError("db unavailable")

        monkeypatch.setattr(recording, "_write_best_effort", failing_write)
        await record_llm_attempt_async_best_effort(
            provider="openai", model="m", feature="f", plan="pro"
        )


class _FakeProvider(BaseLLMProvider):
    def __init__(self, *, fail=None, tag="ok", model=None, usage=None, cost=0.0, pricing_known=True):
        super().__init__("synthetic-key")
        self.fail = fail
        self.tag = tag
        self.calls = 0
        self._model = model
        self._usage = usage or {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}
        self._cost = cost
        self._pricing_known = pricing_known

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        if self.fail is not None:
            raise self.fail
        return LLMResponse(
            content=self.tag,
            model=self._model or request.model,
            provider=self.tag,
            usage=dict(self._usage),
            cost=self._cost,
            latency=0.01,
            finish_reason="stop",
            pricing_known=self._pricing_known,
        )

    async def validate_api_key(self) -> bool:
        return True

    def get_capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(1000, True, False, False, 0.5, 0.5, 1, 1)

    def get_available_models(self):
        return ["m"]


class _RateLimitError(Exception):
    pass


class TestMultiProviderFallbackTelemetry:
    @pytest.mark.asyncio
    async def test_primary_success_records_normalized_provider_and_requested_model(self, monkeypatch):
        recorder = AsyncMock()
        monkeypatch.setattr(provider_service, "record_llm_attempt_async_best_effort", recorder)
        svc = MultiProviderLLMService()
        svc.add_provider(
            "openai_123e4567-e89b-12d3-a456-426614174000",
            _FakeProvider(tag="openai", cost=0.002),
        )
        req = LLMRequest(messages=[], model="gpt-4o-mini", user_id="123e4567-e89b-12d3-a456-426614174000")
        response = await svc.generate(req, provider_name="openai_123e4567-e89b-12d3-a456-426614174000")
        assert response.content == "openai"
        assert recorder.await_count == 1
        kwargs = recorder.await_args.kwargs
        assert kwargs["provider"] == "openai"
        assert kwargs["model"] == "gpt-4o-mini"
        assert kwargs["requested_provider"] == "openai"
        assert kwargs["requested_model"] == "gpt-4o-mini"
        assert kwargs["fallback_reason"] == "none"
        assert kwargs["status"] == "success"
        assert kwargs["prompt_id"] == "byok.generate"
        assert kwargs["input_tokens"] == 12
        assert kwargs["output_tokens"] == 8
        assert kwargs["cost_usd"] == 0.002
        assert "123e4567" not in json.dumps(kwargs, default=str)

    @pytest.mark.asyncio
    async def test_dated_snapshot_response_model_is_not_model_override(self, monkeypatch):
        recorder = AsyncMock()
        monkeypatch.setattr(provider_service, "record_llm_attempt_async_best_effort", recorder)
        svc = MultiProviderLLMService()
        svc.add_provider(
            "openai_userA",
            _FakeProvider(tag="openai", model="gpt-4o-mini-2024-07-18"),
        )
        req = LLMRequest(messages=[], model="gpt-4o-mini", user_id="userA")
        response = await svc.generate(req, provider_name="openai_userA")
        assert response.model == "gpt-4o-mini-2024-07-18"
        kwargs = recorder.await_args.kwargs
        assert kwargs["model"] == "gpt-4o-mini-2024-07-18"
        assert kwargs["requested_model"] == "gpt-4o-mini"
        assert kwargs["fallback_reason"] == "none"

        recorder.reset_mock()
        svc2 = MultiProviderLLMService()
        svc2.add_provider(
            "openai_userA",
            _FakeProvider(tag="openai", model="gpt-4o"),
        )
        await svc2.generate(req, provider_name="openai_userA")
        assert recorder.await_args.kwargs["fallback_reason"] == "model_override"

    @pytest.mark.asyncio
    async def test_primary_failure_and_same_user_fallback_success(self, monkeypatch):
        recorder = AsyncMock()
        monkeypatch.setattr(provider_service, "record_llm_attempt_async_best_effort", recorder)
        svc = MultiProviderLLMService()
        primary = _FakeProvider(fail=_RateLimitError("secret provider text"))
        fallback = _FakeProvider(tag="anthropic")
        other_user = _FakeProvider(tag="other")
        svc.add_provider("openai_userA", primary)
        svc.add_provider("anthropic_userA", fallback)
        svc.add_provider("openai_userB", other_user)
        req = LLMRequest(messages=[], model="m", user_id="userA")
        response = await svc.generate(req, provider_name="openai_userA", fallback=True)
        assert response.content == "anthropic"
        assert primary.calls == 1 and fallback.calls == 1 and other_user.calls == 0
        assert recorder.await_count == 2
        primary_row = recorder.await_args_list[0].kwargs
        fallback_row = recorder.await_args_list[1].kwargs
        assert primary_row["provider"] == "openai"
        assert primary_row["requested_provider"] == "openai"
        assert primary_row["fallback_reason"] == "none"
        assert primary_row["status"] == "error"
        assert primary_row["error_class"] == "rate_limit"
        assert fallback_row["provider"] == "anthropic"
        assert fallback_row["requested_provider"] == "openai"
        assert fallback_row["requested_model"] == "m"
        assert fallback_row["fallback_reason"] == "rate_limit"
        assert fallback_row["status"] == "success"
        for row in (primary_row, fallback_row):
            stored_fields = {key: value for key, value in row.items() if key != "exc"}
            assert "userA" not in json.dumps(stored_fields, default=str)
            assert "secret provider text" not in json.dumps(stored_fields, default=str)

    @pytest.mark.asyncio
    async def test_all_fallbacks_fail_records_each_same_user_attempt_and_raises_original(self, monkeypatch):
        recorder = AsyncMock()
        monkeypatch.setattr(provider_service, "record_llm_attempt_async_best_effort", recorder)
        svc = MultiProviderLLMService()
        primary_error = TimeoutError("secret timeout")
        svc.add_provider("openai_userA", _FakeProvider(fail=primary_error))
        svc.add_provider("anthropic_userA", _FakeProvider(fail=RuntimeError("secret fallback")))
        svc.add_provider("openai_userB", _FakeProvider(tag="other"))
        req = LLMRequest(messages=[], model="m", user_id="userA")
        with pytest.raises(TimeoutError) as raised:
            await svc.generate(req, provider_name="openai_userA", fallback=True)
        assert raised.value is primary_error
        assert recorder.await_count == 2
        rows = [call.kwargs for call in recorder.await_args_list]
        assert rows[0]["provider"] == "openai" and rows[0]["error_class"] == "timeout"
        assert rows[0]["fallback_reason"] == "none"
        assert rows[1]["provider"] == "anthropic"
        assert rows[1]["fallback_reason"] == "timeout"
        assert rows[1]["status"] == "error"
        stored_fields = [
            {key: value for key, value in row.items() if key != "exc"} for row in rows
        ]
        assert "secret" not in json.dumps(stored_fields, default=str)

    @pytest.mark.asyncio
    async def test_cross_user_fallback_stays_blocked_and_opt_in(self, monkeypatch):
        recorder = AsyncMock()
        monkeypatch.setattr(provider_service, "record_llm_attempt_async_best_effort", recorder)
        svc = MultiProviderLLMService()
        other = _FakeProvider(tag="other")
        svc.add_provider("openai_userA", _FakeProvider(fail=RuntimeError("boom")))
        svc.add_provider("openai_userB", other)
        req = LLMRequest(messages=[], model="m", user_id="userA")
        with pytest.raises(RuntimeError):
            await svc.generate(req, provider_name="openai_userA", fallback=True)
        assert other.calls == 0
        assert recorder.await_count == 1
        # Fallback is OFF by default even when same-user providers exist.
        svc2 = MultiProviderLLMService()
        fallback = _FakeProvider(tag="same-user")
        svc2.add_provider("openai_userA", _FakeProvider(fail=RuntimeError("boom")))
        svc2.add_provider("anthropic_userA", fallback)
        with pytest.raises(RuntimeError):
            await svc2.generate(req, provider_name="openai_userA")
        assert fallback.calls == 0


class TestInstrumentationCoverage:
    def test_worker_and_engine_modules_reference_registry_and_recorder(self):
        root = Path(__file__).parents[1] / "app"
        files = {
            "workers/llm_worker.py": ("RESUME_OPTIMIZATION", "requested_provider", "fallback_reason"),
            "workers/cover_letter_worker.py": ("COVER_LETTER", "requested_provider", "fallback_reason"),
            "workers/orchestrator.py": ("RESUME_OPTIMIZATION", "requested_provider", "fallback_reason"),
            "workers/ats_worker.py": ("ATS_DEEP_ANALYSIS", "record_llm_attempt_async_best_effort"),
            "workers/converter_worker.py": ("DOCUMENT_CONVERSION", "record_llm_attempt_best_effort"),
            "workers/interview_prep_worker.py": ("INTERVIEW_PREP_GENERATION", "record_llm_attempt_best_effort"),
            "services/llm_service.py": ("RESUME_OPTIMIZATION", "requested_provider", "fallback_reason"),
            "services/resume_engine/provider.py": ("prompt_for_stage", "requested_provider", "fallback_reason"),
            "services/resume_engine/optimizer.py": ("COMPACT_OPTIMIZER", "requested_provider", "fallback_reason"),
            "services/resume_engine/ledger.py": ("prompt_for_stage", "prompt_id", "prompt_version"),
            "services/career_path_service.py": ("CAREER_PATH_ANALYSIS", "record_llm_attempt_async_best_effort"),
            "services/error_explainer_service.py": ("ERROR_EXPLAINER", "record_llm_attempt_async_best_effort"),
            "services/github_projects_service.py": ("GITHUB_PROJECT_SUMMARY", "record_llm_attempt_best_effort"),
            "services/url_projects_service.py": ("URL_PROJECT_EXTRACTION", "record_llm_attempt_best_effort"),
            "api/ai_routes.py": ("AI_BULLETS", "record_llm_attempt_async_best_effort"),
            "api/interview_routes.py": ("INTERVIEW_SIMULATION", "record_llm_attempt_async_best_effort"),
            "api/outreach_routes.py": ("OUTREACH_DRAFT", "record_llm_attempt_async_best_effort"),
        }
        for relative, tokens in files.items():
            source = (root / relative).read_text(encoding="utf-8")
            for token in tokens:
                assert token in source, f"{relative} missing {token}"

    def test_orchestrator_compact_attempt_records_prompt_identity_and_tokens(self, monkeypatch):
        import app.services.resume_engine.document as document_module
        import app.services.resume_engine.optimizer as optimizer_module
        import app.workers.orchestrator as orchestrator

        source = (
            "\\documentclass{article}\r\n\\begin{document}\r\n\\section*{Experience}\r\n"
            "\\begin{itemize}\r\n  \\item Built Python tools for 12 customers.\r\n"
            "\\end{itemize}\r\n\\end{document}\r\n"
        )
        snapshot = document_module.project_literal_bullets(source)
        node = snapshot.nodes[0]
        patch_response = json.dumps(
            {
                "base_revision": snapshot.revision,
                "changes": [
                    {
                        "node_id": node.node_id,
                        "expected_node_revision": node.revision,
                        "operation": "replace_text",
                        "text": "Developed Python tools for 12 customers.",
                        "evidence_ids": [node.node_id],
                        "reason_code": "clarity",
                    }
                ],
            }
        )
        usage = NS(total_tokens=80, prompt_tokens=50, completion_tokens=30)
        client = MagicMock()
        client.chat.completions.create.return_value = iter(
            [
                NS(
                    usage=None,
                    choices=[
                        NS(
                            delta=NS(content=patch_response, refusal=None),
                            finish_reason="stop",
                        )
                    ],
                ),
                NS(usage=usage, choices=[]),
            ]
        )
        recorder = MagicMock()
        monkeypatch.setattr(optimizer_module, "record_llm_attempt_best_effort", recorder)
        monkeypatch.setattr(orchestrator.settings, "RESUME_COMPACT_PATCHES_ENABLED", True)
        monkeypatch.setattr(orchestrator.settings, "OPENAI_BASE_URL", "")
        monkeypatch.setattr(orchestrator.settings, "OPENAI_API_KEY", "platform-key")
        monkeypatch.setattr(orchestrator.openai, "OpenAI", MagicMock(return_value=client))
        monkeypatch.setattr(orchestrator, "is_cancelled", lambda _: False)
        monkeypatch.setattr(orchestrator, "publish_event", MagicMock())

        result = orchestrator._run_llm_stage(
            "job-1", source, None, "balanced", "tenant-key", model="gpt-4o-mini", plan="pro"
        )
        assert "Developed Python" in result[0]
        recorder.assert_called_once()
        kwargs = recorder.call_args.kwargs
        assert kwargs["provider"] == "openai"
        assert kwargs["model"] == "gpt-4o-mini"
        assert kwargs["prompt_id"] == "resume.compact_optimizer"
        assert kwargs["prompt_version"] == "v1"
        assert kwargs["plan"] == "pro"
        assert kwargs["fallback_reason"] == "none"
        assert kwargs["input_tokens"] == 50
        assert kwargs["output_tokens"] == 30
        assert kwargs["status"] == "success"

    def test_orchestrator_legacy_attempt_records_prompt_and_tokens(self, monkeypatch):
        import app.workers.orchestrator as orchestrator

        valid = "\\documentclass{article}\\begin{document}Jane\\end{document}"
        raw = f"<<<LATEX>>>{valid}<<<END_LATEX>>><<<CHANGES>>>[]<<<END_CHANGES>>>"
        client = MagicMock()
        client.chat.completions.create.return_value = iter(
            [
                NS(
                    usage=None,
                    choices=[
                        NS(
                            delta=NS(content=raw, refusal=None),
                            finish_reason="stop",
                        )
                    ],
                ),
                NS(
                    usage=NS(total_tokens=12, prompt_tokens=7, completion_tokens=5),
                    choices=[],
                ),
            ]
        )
        recorder = MagicMock()
        monkeypatch.setattr(orchestrator, "record_llm_attempt_best_effort", recorder)
        monkeypatch.setattr(orchestrator.settings, "RESUME_COMPACT_PATCHES_ENABLED", False)
        monkeypatch.setattr(orchestrator.settings, "OPENAI_BASE_URL", "")
        monkeypatch.setattr(orchestrator.settings, "OPENAI_MODEL", "test-model")
        monkeypatch.setattr(orchestrator.settings, "OPENAI_API_KEY", "platform-key")
        monkeypatch.setattr(orchestrator.openai, "OpenAI", MagicMock(return_value=client))
        monkeypatch.setattr(orchestrator, "is_cancelled", lambda _: False)
        monkeypatch.setattr(orchestrator, "publish_event", MagicMock())
        monkeypatch.setattr(
            orchestrator.llm_service,
            "_create_optimization_prompt",
            lambda *_, **__: "legacy prompt",
        )

        latex, changes, tokens, _ = orchestrator._run_llm_stage(
            "job-2", valid, None, "balanced", "tenant-key", plan="free"
        )
        assert latex == valid
        assert tokens == 12
        recorder.assert_called_once()
        kwargs = recorder.call_args.kwargs
        assert kwargs["provider"] == "openai"
        assert kwargs["requested_provider"] == "openai"
        assert kwargs["requested_model"] == "test-model"
        assert kwargs["fallback_reason"] == "none"
        assert kwargs["prompt_id"] == "resume.optimization"
        assert kwargs["prompt_version"] == "v1"
        assert kwargs["input_tokens"] == 7
        assert kwargs["output_tokens"] == 5
        assert kwargs["status"] == "success"

    @pytest.mark.asyncio
    async def test_llm_service_optimize_resume_records_prompt_and_tokens(self, monkeypatch):
        class Encoding:
            @staticmethod
            def encode(text):
                return text.split()

        valid = "\\documentclass{article}\\begin{document}Jane\\end{document}"
        content = (
            f"<<<LATEX>>>{valid}<<<END_LATEX>>><<<CHANGES>>>[]<<<END_CHANGES>>>"
        )
        service = llm_module.LLMService.__new__(llm_module.LLMService)
        service.encoding = Encoding()
        service.client = MagicMock()
        service.client.chat.completions.create = AsyncMock(
            return_value=NS(
                choices=[NS(message=NS(content=content))],
                usage=NS(total_tokens=42, prompt_tokens=30, completion_tokens=12),
            )
        )
        recorder = AsyncMock()
        monkeypatch.setattr(llm_module, "record_llm_attempt_async_best_effort", recorder)
        monkeypatch.setattr(llm_module, "record_llm_call", MagicMock())
        monkeypatch.setattr(llm_module.settings, "OPENAI_API_KEY", "synthetic-key")
        monkeypatch.setattr(llm_module.settings, "OPENAI_BASE_URL", "")
        monkeypatch.setattr(llm_module.settings, "OPENAI_MODEL", "gpt-4o-mini")
        response = await service.optimize_resume(
            llm_module.OptimizationRequest(
                latex_content=valid, job_description="Python role"
            )
        )
        assert response.success is True
        recorder.assert_awaited_once()
        kwargs = recorder.await_args.kwargs
        assert kwargs["provider"] == "openai"
        assert kwargs["model"] == "gpt-4o-mini"
        assert kwargs["requested_provider"] == "openai"
        assert kwargs["requested_model"] == "gpt-4o-mini"
        assert kwargs["prompt_id"] == "resume.optimization"
        assert kwargs["prompt_version"] == "v1"
        assert kwargs["input_tokens"] == 30
        assert kwargs["output_tokens"] == 12
        assert kwargs["status"] == "success"


def _stream_chunk(*, text=None, usage=None, finish_reason=None):
    choices = (
        [NS(delta=NS(content=text), finish_reason=finish_reason)]
        if text is not None or finish_reason is not None
        else []
    )
    return NS(usage=usage, choices=choices)


GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai/"
VALID_LATEX_DOC = r"\documentclass{article}\begin{document}Jane\end{document}"
VALID_DELIM = (
    f"<<<LATEX>>>{VALID_LATEX_DOC}<<<END_LATEX>>>"
    "<<<CHANGES>>>[]<<<END_CHANGES>>>"
)


class TestConfiguredProviderIsNotFallback:
    def test_resume_engine_service_uses_configured_provider_identity(self, monkeypatch):
        from app.core.config import settings
        from app.services.resume_engine.provider import resolve_provider
        from app.services.resume_engine.service import _attempt_identity_for_provider

        monkeypatch.setattr(settings, "OPENAI_BASE_URL", GEMINI_BASE)
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "platform-key")
        monkeypatch.setattr(settings, "OPENAI_MODEL", "gemini-2.0-flash")
        monkeypatch.setattr(
            settings,
            "RESUME_ENGINE_MODEL_PRICING",
            {
                "openai:gpt-4o-mini": {"input_per_million": 0.15, "output_per_million": 0.6},
                "gemini:gemini-2.0-flash": {"input_per_million": 0.1, "output_per_million": 0.4},
            },
        )
        spec = resolve_provider("platform-key", "gemini-2.0-flash")
        assert spec.provider == "gemini"
        requested_provider, requested_model, fallback_reason = _attempt_identity_for_provider(
            spec, None, None
        )
        assert requested_provider == "gemini"
        assert requested_model == "gemini-2.0-flash"
        assert fallback_reason == "none"
        assert _attempt_identity_for_provider(spec, "openai", "gpt-4o-mini")[2] == "model_override"

    def test_llm_worker_configured_provider_is_not_fallback(self, monkeypatch):
        import app.workers.llm_worker as llm_worker
        from app.core.config import settings

        monkeypatch.setattr(settings, "OPENAI_API_KEY", "platform-key")
        monkeypatch.setattr(settings, "OPENAI_BASE_URL", GEMINI_BASE)
        monkeypatch.setattr(settings, "OPENAI_MODEL", "gpt-4o-mini")
        monkeypatch.setattr(settings, "OPENAI_MAX_TOKENS", 1000)
        monkeypatch.setattr(settings, "OPENAI_TEMPERATURE", 0.2)
        monkeypatch.setattr(settings, "RESUME_COMPACT_PATCHES_ENABLED", False)

        client = MagicMock()
        client.chat.completions.create.return_value = iter(
            [
                _stream_chunk(text=VALID_DELIM, finish_reason="stop"),
                _stream_chunk(
                    usage=NS(total_tokens=12, prompt_tokens=7, completion_tokens=5)
                ),
            ]
        )
        constructor = MagicMock(return_value=client)
        recorder = MagicMock()
        monkeypatch.setattr(llm_worker.openai, "OpenAI", constructor)
        monkeypatch.setattr(llm_worker, "record_llm_attempt_best_effort", recorder)
        monkeypatch.setattr(llm_worker, "get_worker_redis", MagicMock())
        monkeypatch.setattr(llm_worker, "admit_worker", lambda *a, **k: True)
        monkeypatch.setattr(llm_worker, "is_cancelled", lambda _: False)
        monkeypatch.setattr(llm_worker, "publish_event", MagicMock())
        monkeypatch.setattr(llm_worker, "publish_job_result", lambda *a, **k: True)
        monkeypatch.setattr(llm_worker.llm_service, "extract_keywords_from_job_description", lambda *_: [])
        monkeypatch.setattr(
            llm_worker.llm_service, "_create_optimization_prompt", lambda *a, **k: "prompt"
        )
        monkeypatch.setattr(llm_worker.llm_service, "count_tokens", lambda *_: 50)

        result = llm_worker.optimize_resume_task(
            VALID_LATEX_DOC, "Python role", job_id="job-llm-config", user_api_key=None
        )
        assert result["success"] is True
        assert constructor.call_args.kwargs["base_url"] == GEMINI_BASE
        recorder.assert_called_once()
        kwargs = recorder.call_args.kwargs
        assert kwargs["provider"] == "gemini"
        assert kwargs["requested_provider"] == "gemini"
        assert kwargs["fallback_reason"] == "none"
        assert kwargs["prompt_id"] == "resume.optimization"
        assert kwargs["status"] == "success"

    def test_llm_worker_stream_to_nonstream_retry_records_both_attempts(self, monkeypatch):
        import app.workers.llm_worker as llm_worker
        from app.core.config import settings

        monkeypatch.setattr(settings, "OPENAI_API_KEY", "platform-key")
        monkeypatch.setattr(settings, "OPENAI_BASE_URL", GEMINI_BASE)
        monkeypatch.setattr(settings, "OPENAI_MODEL", "gpt-4o-mini")
        monkeypatch.setattr(settings, "OPENAI_MAX_TOKENS", 1000)
        monkeypatch.setattr(settings, "OPENAI_TEMPERATURE", 0.2)
        monkeypatch.setattr(settings, "RESUME_COMPACT_PATCHES_ENABLED", False)

        client = MagicMock()
        client.chat.completions.create.side_effect = [
            iter(
                [
                    _stream_chunk(
                        usage=NS(total_tokens=78, prompt_tokens=0, completion_tokens=0)
                    )
                ]
            ),
            NS(
                choices=[NS(message=NS(content=VALID_DELIM))],
                usage=NS(total_tokens=150, prompt_tokens=10, completion_tokens=140),
            ),
        ]
        recorder = MagicMock()
        monkeypatch.setattr(llm_worker.openai, "OpenAI", MagicMock(return_value=client))
        monkeypatch.setattr(llm_worker, "record_llm_attempt_best_effort", recorder)
        monkeypatch.setattr(llm_worker, "get_worker_redis", MagicMock())
        monkeypatch.setattr(llm_worker, "admit_worker", lambda *a, **k: True)
        monkeypatch.setattr(llm_worker, "is_cancelled", lambda _: False)
        monkeypatch.setattr(llm_worker, "publish_event", MagicMock())
        monkeypatch.setattr(llm_worker, "publish_job_result", lambda *a, **k: True)
        monkeypatch.setattr(llm_worker.llm_service, "extract_keywords_from_job_description", lambda *_: [])
        monkeypatch.setattr(
            llm_worker.llm_service, "_create_optimization_prompt", lambda *a, **k: "prompt"
        )
        monkeypatch.setattr(llm_worker.llm_service, "count_tokens", lambda *_: 50)

        result = llm_worker.optimize_resume_task(
            VALID_LATEX_DOC, "Python role", job_id="job-llm-stream-fallback", user_api_key=None
        )
        assert result["success"] is True
        assert client.chat.completions.create.call_count == 2
        assert recorder.call_count == 2
        first = recorder.call_args_list[0].kwargs
        second = recorder.call_args_list[1].kwargs
        assert first["status"] == "error"
        assert first["retry_reason"] == "empty_output"
        assert first["error_class"] == "invalid_response"
        assert first["attempt_number"] == 1
        assert first["provider"] == "gemini"
        assert first["requested_provider"] == "gemini"
        assert second["status"] == "success"
        assert second["attempt_number"] == 2
        assert second["fallback_reason"] == "none"
        assert second["prompt_id"] == "resume.optimization"

    def test_cover_letter_worker_configured_provider_is_not_fallback(self, monkeypatch):
        import app.workers.cover_letter_worker as cover_worker
        from app.core.config import settings

        monkeypatch.setattr(settings, "OPENAI_API_KEY", "platform-key")
        monkeypatch.setattr(settings, "OPENAI_BASE_URL", GEMINI_BASE)
        monkeypatch.setattr(settings, "OPENAI_MODEL", "gpt-4o-mini")
        monkeypatch.setattr(settings, "OPENAI_MAX_TOKENS", 1000)
        monkeypatch.setattr(settings, "OPENAI_TEMPERATURE", 0.2)

        cover_raw = f"<<<LATEX>>>{VALID_LATEX_DOC}<<<END_LATEX>>>"
        client = MagicMock()
        client.chat.completions.create.return_value = iter(
            [
                _stream_chunk(text=cover_raw, finish_reason="stop"),
                _stream_chunk(
                    usage=NS(total_tokens=20, prompt_tokens=12, completion_tokens=8)
                ),
            ]
        )
        constructor = MagicMock(return_value=client)
        recorder = MagicMock()
        monkeypatch.setattr(cover_worker.openai, "OpenAI", constructor)
        monkeypatch.setattr(cover_worker, "record_llm_attempt_best_effort", recorder)
        monkeypatch.setattr(cover_worker, "get_worker_redis", MagicMock())
        monkeypatch.setattr(cover_worker, "admit_worker", lambda *a, **k: True)
        monkeypatch.setattr(cover_worker, "is_cancelled", lambda _: False)
        monkeypatch.setattr(cover_worker, "publish_event", MagicMock())
        monkeypatch.setattr(cover_worker, "publish_job_result", lambda *a, **k: True)
        monkeypatch.setattr(
            cover_worker.document_converter_service,
            "validate_latex_output",
            lambda *_: (True, ""),
        )

        result = cover_worker.generate_cover_letter_task(
            VALID_LATEX_DOC,
            "Python role",
            job_id="job-cover-config",
            cover_letter_id=None,
            user_api_key=None,
        )
        assert result["success"] is True
        assert constructor.call_args.kwargs["base_url"] == GEMINI_BASE
        recorder.assert_called_once()
        kwargs = recorder.call_args.kwargs
        assert kwargs["provider"] == "gemini"
        assert kwargs["requested_provider"] == "gemini"
        assert kwargs["fallback_reason"] == "none"
        assert kwargs["prompt_id"] == "cover_letter.generation"
        assert kwargs["status"] == "success"

    def test_orchestrator_configured_provider_is_not_fallback(self, monkeypatch):
        import app.workers.orchestrator as orchestrator
        from app.core.config import settings

        monkeypatch.setattr(settings, "OPENAI_API_KEY", "platform-key")
        monkeypatch.setattr(settings, "OPENAI_BASE_URL", GEMINI_BASE)
        monkeypatch.setattr(settings, "OPENAI_MODEL", "gpt-4o-mini")
        monkeypatch.setattr(settings, "OPENAI_MAX_TOKENS", 1000)
        monkeypatch.setattr(settings, "OPENAI_TEMPERATURE", 0.2)
        monkeypatch.setattr(settings, "RESUME_COMPACT_PATCHES_ENABLED", False)

        client = MagicMock()
        client.chat.completions.create.return_value = iter(
            [
                _stream_chunk(text=VALID_DELIM, finish_reason="stop"),
                _stream_chunk(
                    usage=NS(total_tokens=12, prompt_tokens=7, completion_tokens=5)
                ),
            ]
        )
        constructor = MagicMock(return_value=client)
        recorder = MagicMock()
        monkeypatch.setattr(orchestrator.openai, "OpenAI", constructor)
        monkeypatch.setattr(orchestrator, "record_llm_attempt_best_effort", recorder)
        monkeypatch.setattr(orchestrator, "is_cancelled", lambda _: False)
        monkeypatch.setattr(orchestrator, "publish_event", MagicMock())
        monkeypatch.setattr(
            orchestrator.llm_service,
            "_create_optimization_prompt",
            lambda *a, **k: "prompt",
        )

        latex, _changes, tokens, _elapsed = orchestrator._run_llm_stage(
            "job-orch-config",
            VALID_LATEX_DOC,
            None,
            "balanced",
            "platform-key",
            plan="free",
        )
        assert latex == VALID_LATEX_DOC
        assert tokens == 12
        assert constructor.call_args.kwargs["base_url"] == GEMINI_BASE
        recorder.assert_called_once()
        kwargs = recorder.call_args.kwargs
        assert kwargs["provider"] == "gemini"
        assert kwargs["requested_provider"] == "gemini"
        assert kwargs["fallback_reason"] == "none"
        assert kwargs["prompt_id"] == "resume.optimization"
        assert kwargs["status"] == "success"

    @pytest.mark.asyncio
    async def test_llm_service_configured_provider_is_not_fallback(self, monkeypatch):
        from app.core.config import settings

        class Encoding:
            @staticmethod
            def encode(text):
                return text.split()

        content = f"<<<LATEX>>>{VALID_LATEX_DOC}<<<END_LATEX>>><<<CHANGES>>>[]<<<END_CHANGES>>>"
        service = llm_module.LLMService.__new__(llm_module.LLMService)
        service.encoding = Encoding()
        service.client = MagicMock()
        service.client.chat.completions.create = AsyncMock(
            return_value=NS(
                choices=[NS(message=NS(content=content))],
                usage=NS(total_tokens=42, prompt_tokens=30, completion_tokens=12),
            )
        )
        recorder = AsyncMock()
        monkeypatch.setattr(llm_module, "record_llm_attempt_async_best_effort", recorder)
        monkeypatch.setattr(llm_module, "record_llm_call", MagicMock())
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "platform-key")
        monkeypatch.setattr(settings, "OPENAI_BASE_URL", GEMINI_BASE)
        monkeypatch.setattr(settings, "OPENAI_MODEL", "gpt-4o-mini")

        response = await service.optimize_resume(
            llm_module.OptimizationRequest(
                latex_content=VALID_LATEX_DOC, job_description="Python role"
            )
        )
        assert response.success is True
        recorder.assert_awaited_once()
        kwargs = recorder.await_args.kwargs
        assert kwargs["provider"] == "gemini"
        assert kwargs["requested_provider"] == "gemini"
        assert kwargs["model"] == "gpt-4o-mini"
        assert kwargs["requested_model"] == "gpt-4o-mini"
        assert kwargs["fallback_reason"] == "none"
        assert kwargs["status"] == "success"


class TestRemainingCallPathInstrumentation:
    @pytest.mark.asyncio
    async def test_ai_routes_helper_records_success_and_failure(self, monkeypatch):
        from app.api import ai_routes
        from app.core.config import settings

        monkeypatch.setattr(settings, "OPENAI_BASE_URL", GEMINI_BASE)
        monkeypatch.setattr(settings, "OPENAI_MODEL", "gpt-4o-mini")
        recorder = AsyncMock()
        monkeypatch.setattr(ai_routes, "record_llm_attempt_async_best_effort", recorder)
        resolved = ai_routes.ResolvedAIKey("platform-key", False)
        client = MagicMock()
        client.chat.completions.create = AsyncMock(
            return_value=NS(usage=NS(prompt_tokens=5, completion_tokens=3))
        )
        await ai_routes._create_ai_completion(
            client,
            resolved,
            prompt=ai_routes.AI_BULLETS,
            feature="ai_bullets",
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "secret prompt text"}],
        )
        kwargs = recorder.await_args.kwargs
        assert kwargs["provider"] == "gemini"
        assert kwargs["requested_provider"] == "gemini"
        assert kwargs["fallback_reason"] == "none"
        assert kwargs["prompt_id"] == "ai.bullets"
        assert kwargs["input_tokens"] == 5
        assert kwargs["output_tokens"] == 3
        assert kwargs["status"] == "success"
        assert "secret prompt text" not in str(kwargs)

        recorder.reset_mock()
        client.chat.completions.create = AsyncMock(side_effect=TimeoutError("secret"))
        with pytest.raises(TimeoutError):
            await ai_routes._create_ai_completion(
                client,
                resolved,
                prompt=ai_routes.AI_SUMMARY,
                feature="ai_summary",
                model="gpt-4o-mini",
                messages=[],
            )
        kwargs = recorder.await_args.kwargs
        assert kwargs["status"] == "timeout"
        assert kwargs["error_class"] == "timeout"
        assert kwargs["prompt_id"] == "ai.summary"
        assert "secret" not in str({k: v for k, v in kwargs.items() if k != "exc"})

    def test_github_projects_service_records_attempt(self, monkeypatch):
        from app.core.config import settings
        from app.services import github_projects_service as github_service

        monkeypatch.setattr(settings, "OPENAI_BASE_URL", GEMINI_BASE)
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "platform-key")
        monkeypatch.setattr(settings, "OPENAI_MODEL", "gpt-4o-mini")
        recorder = MagicMock()
        monkeypatch.setattr(github_service, "record_llm_attempt_best_effort", recorder)
        client = MagicMock()
        client.chat.completions.create.return_value = NS(
            choices=[
                NS(
                    message=NS(
                        content='{"summary":"Built tools","suggested_bullets":["Built tools"],"tech":["Python"]}'
                    )
                )
            ],
            usage=NS(prompt_tokens=11, completion_tokens=7),
        )
        summary = github_service.summarize_project(
            {"name": "demo", "description": "demo repo"},
            "readme text",
            {"Python": 100},
            api_key=None,
            client=client,
        )
        assert summary["summary"] == "Built tools"
        recorder.assert_called_once()
        kwargs = recorder.call_args.kwargs
        assert kwargs["provider"] == "gemini"
        assert kwargs["requested_provider"] == "gemini"
        assert kwargs["fallback_reason"] == "none"
        assert kwargs["prompt_id"] == "projects.github_summary"
        assert kwargs["input_tokens"] == 11
        assert kwargs["output_tokens"] == 7
        assert kwargs["status"] == "success"

    def test_url_projects_service_records_attempt(self, monkeypatch):
        from app.core.config import settings
        from app.services import url_projects_service as url_service

        monkeypatch.setattr(settings, "OPENAI_BASE_URL", GEMINI_BASE)
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "platform-key")
        monkeypatch.setattr(settings, "OPENAI_MODEL", "gpt-4o-mini")
        recorder = MagicMock()
        monkeypatch.setattr(url_service, "record_llm_attempt_best_effort", recorder)
        client = MagicMock()
        client.chat.completions.create.return_value = NS(
            choices=[
                NS(
                    message=NS(
                        content='[{"title":"Portfolio","description":"Built site","tech":["React"]}]'
                    )
                )
            ],
            usage=NS(prompt_tokens=9, completion_tokens=6),
        )
        projects = url_service.extract_projects(
            "Portfolio project text",
            "https://example.com",
            api_key=None,
            client=client,
        )
        assert projects and projects[0]["title"] == "Portfolio"
        recorder.assert_called_once()
        kwargs = recorder.call_args.kwargs
        assert kwargs["provider"] == "gemini"
        assert kwargs["requested_provider"] == "gemini"
        assert kwargs["fallback_reason"] == "none"
        assert kwargs["prompt_id"] == "projects.url_extraction"
        assert kwargs["input_tokens"] == 9
        assert kwargs["output_tokens"] == 6
        assert kwargs["status"] == "success"

    @pytest.mark.asyncio
    async def test_error_explainer_records_attempt(self, monkeypatch):
        import openai as openai_sdk

        from app.core.config import settings
        from app.services import error_explainer_service as explainer_module

        monkeypatch.setattr(settings, "OPENAI_BASE_URL", GEMINI_BASE)
        monkeypatch.setattr(settings, "OPENAI_MODEL", "gpt-4o-mini")
        recorder = AsyncMock()
        monkeypatch.setattr(
            explainer_module, "record_llm_attempt_async_best_effort", recorder
        )
        client = MagicMock()
        client.chat.completions.create = AsyncMock(
            return_value=NS(
                choices=[
                    NS(
                        message=NS(
                            content='{"explanation":"bad","suggested_fix":"fix","corrected_code":null}'
                        )
                    )
                ],
                usage=NS(prompt_tokens=8, completion_tokens=4),
            )
        )
        monkeypatch.setattr(openai_sdk, "AsyncOpenAI", MagicMock(return_value=client))
        result = await explainer_module.error_explainer_service.explain_with_llm(
            "err",
            "latex",
            1,
            "platform-key",
            platform_key=True,
        )
        assert result["explanation"] == "bad"
        recorder.assert_awaited_once()
        kwargs = recorder.await_args.kwargs
        assert kwargs["provider"] == "gemini"
        assert kwargs["requested_provider"] == "gemini"
        assert kwargs["fallback_reason"] == "none"
        assert kwargs["prompt_id"] == "error.explainer"
        assert kwargs["input_tokens"] == 8
        assert kwargs["output_tokens"] == 4
        assert kwargs["status"] == "success"

    @pytest.mark.asyncio
    async def test_career_path_service_records_attempt(self, monkeypatch):
        import openai as openai_sdk

        from app.core.config import settings
        from app.services import career_path_service as career_module

        monkeypatch.setattr(settings, "OPENAI_BASE_URL", GEMINI_BASE)
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "platform-key")
        recorder = AsyncMock()
        monkeypatch.setattr(
            career_module, "record_llm_attempt_async_best_effort", recorder
        )
        client = MagicMock()
        client.chat.completions.create = AsyncMock(
            return_value=NS(
                choices=[NS(message=NS(content='{"ok": true}'))],
                usage=NS(prompt_tokens=6, completion_tokens=4),
            )
        )
        monkeypatch.setattr(openai_sdk, "AsyncOpenAI", MagicMock(return_value=client))
        text = await career_module.career_path_service._llm_complete(
            "system", "user", api_key=None
        )
        assert text == '{"ok": true}'
        recorder.assert_awaited_once()
        kwargs = recorder.await_args.kwargs
        assert kwargs["provider"] == "gemini"
        assert kwargs["requested_provider"] == "gemini"
        assert kwargs["fallback_reason"] == "none"
        assert kwargs["prompt_id"] == "career_path.analysis"
        assert kwargs["input_tokens"] == 6
        assert kwargs["output_tokens"] == 4
        assert kwargs["status"] == "success"

    @pytest.mark.asyncio
    async def test_prompt_version_comparison_requires_prompt_id(self):
        from app.services.admin_ai_prompt_versions_service import prompt_versions_snapshot

        with pytest.raises(ValueError, match="prompt_id is required"):
            await prompt_versions_snapshot(
                None, days=30, version_a="v1", version_b="v2"
            )

    @pytest.mark.asyncio
    async def test_cost_estimates_only_flag_unknown_pricing_with_tokens(self):
        from app.services import admin_ai_prompt_versions_service as prompt_service

        class Result:
            def __init__(self, rows):
                self._rows = rows

            def all(self):
                return self._rows

        class DB:
            def __init__(self, rows):
                self._rows = rows

            async def execute(self, _stmt):
                return Result(self._rows)

        rows = [
            NS(
                prompt_id="priced.no_tokens",
                prompt_version="v1",
                provider="openai",
                model="gpt-4o-mini",
                missing_cost_attempts=2,
                missing_with_tokens=0,
                missing_without_tokens=2,
                missing_input_tokens=0,
                missing_output_tokens=0,
            ),
            NS(
                prompt_id="priced.with_tokens",
                prompt_version="v1",
                provider="openai",
                model="gpt-4o-mini",
                missing_cost_attempts=2,
                missing_with_tokens=2,
                missing_without_tokens=0,
                missing_input_tokens=10,
                missing_output_tokens=0,
            ),
            NS(
                prompt_id="unpriced.with_tokens",
                prompt_version="v1",
                provider="openai",
                model="unknown-model",
                missing_cost_attempts=2,
                missing_with_tokens=2,
                missing_without_tokens=0,
                missing_input_tokens=10,
                missing_output_tokens=5,
            ),
        ]
        estimates = await prompt_service._cost_estimates(
            DB(rows), (), group_by_prompt=True
        )
        no_tokens = estimates[("priced.no_tokens", "v1")]
        assert no_tokens["unknown_pricing_attempts"] == 0
        assert no_tokens["estimated_cost_attempts"] == 0
        assert no_tokens["estimated_cost_usd"] == 0.0

        priced = estimates[("priced.with_tokens", "v1")]
        assert priced["unknown_pricing_attempts"] == 0
        assert priced["estimated_cost_attempts"] == 2
        assert priced["estimated_cost_usd"] > 0

        unpriced = estimates[("unpriced.with_tokens", "v1")]
        assert unpriced["unknown_pricing_attempts"] == 2
        assert unpriced["estimated_cost_attempts"] == 2
        assert unpriced["estimated_cost_usd"] > 0
