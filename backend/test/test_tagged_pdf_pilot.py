"""Opt-in tagged PDF pilot (#1288): planning, injection, worker/orchestrator, caching."""

from __future__ import annotations

import io
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

from app.services.render_engine import admission_cache, backend, passes, quality
from app.services.render_engine.backend import RendererBackend
from app.services.render_engine.tagged_pdf import (
    FIXED_DOCUMENT_METADATA,
    TaggingPlan,
    inject_tagging_metadata,
    overlay_tagging_report,
    resolve_tagging_plan,
)
from app.workers import latex_worker as worker
from app.workers import orchestrator
from app.workers.finalization_arbiter import bounded_result_payload
from app.workers.latex_worker import CompilationPersistenceOutcome

VALID_LATEX = r"""\documentclass{article}
\begin{document}
Hello World
\end{document}
"""
TAGGED_PDF = b"%PDF-1.7 TAGGED"
UNTAGGED_PDF = b"%PDF-1.7 UNTAGGED"


def _fake_structure(pdf: bytes) -> dict:
    if pdf == TAGGED_PDF:
        return {"parsed": True, "tagged": "yes", "structure_tree": "present", "language": "en-US"}
    return {"parsed": True, "tagged": "no", "structure_tree": "missing", "language": None}


def test_resolve_tagging_plan_matrix():
    base = {"requested": True, "enabled": True, "compiler": "lualatex"}
    assert resolve_tagging_plan(**base) == TaggingPlan(requested=True, apply=True)
    assert resolve_tagging_plan(requested=False, enabled=True, compiler="lualatex") == TaggingPlan()
    assert resolve_tagging_plan(**{**base, "enabled": False}) == TaggingPlan(
        requested=True, fallback_reason="feature_disabled"
    )
    for compiler in ("pdflatex", "xelatex", "unknown"):
        assert resolve_tagging_plan(**{**base, "compiler": compiler}) == TaggingPlan(
            requested=True, fallback_reason="unsupported_compiler"
        )
    assert resolve_tagging_plan(**base, preview=True) == TaggingPlan(
        requested=True, fallback_reason="preview"
    )
    assert resolve_tagging_plan(**base, draft=True) == TaggingPlan(
        requested=True, fallback_reason="draft_mode"
    )
    assert resolve_tagging_plan(**base, auto_fit=True) == TaggingPlan(
        requested=True, fallback_reason="auto_fit"
    )
    source_cases = {
        r"\DocumentMetadata{lang=en-US,pdfstandard=ua-2,tagging=on}" + "\n" + VALID_LATEX:
            "existing_document_metadata",
        r"\usepackage{tagpdf}" + "\n" + VALID_LATEX: "existing_tagpdf",
        r"\tagpdfsetup{}" + "\n" + VALID_LATEX: "existing_tagpdf",
        r"\usepackage[ngerman]{babel}" + "\n" + VALID_LATEX: "non_english_babel",
        r"\usepackage[main=french]{babel}" + "\n" + VALID_LATEX: "non_english_babel",
        r"\usepackage{polyglossia}\setmainlanguage{german}" + "\n" + VALID_LATEX:
            "non_english_polyglossia",
    }
    for source, reason in source_cases.items():
        assert resolve_tagging_plan(**base, source=source) == TaggingPlan(
            requested=True, fallback_reason=reason
        )
    # Commented mentions and English language declarations remain eligible.
    assert resolve_tagging_plan(
        **base,
        source="% \\DocumentMetadata{lang=fr}\n"
        + r"\usepackage[english]{babel}" + "\n"
        + r"\usepackage{polyglossia}\setmainlanguage{english}" + "\n"
        + VALID_LATEX,
    ) == TaggingPlan(requested=True, apply=True)


def test_inject_tagging_metadata_is_fixed_first_line_and_no_duplicate():
    injected = inject_tagging_metadata(VALID_LATEX)
    assert injected.splitlines()[0] == FIXED_DOCUMENT_METADATA
    assert injected == FIXED_DOCUMENT_METADATA + "\n" + VALID_LATEX
    assert injected.count(FIXED_DOCUMENT_METADATA) == 1
    assert inject_tagging_metadata(injected) == injected

    # User-authored metadata is left alone rather than duplicated.
    existing = r"\DocumentMetadata{lang=fr}" + "\n" + VALID_LATEX
    assert inject_tagging_metadata(existing) == existing

    # A commented mention is a false positive: the fixed line is still prepended.
    commented = "% " + FIXED_DOCUMENT_METADATA + "\n" + VALID_LATEX
    result = inject_tagging_metadata(commented)
    assert result.splitlines()[0] == FIXED_DOCUMENT_METADATA
    assert result.splitlines()[1] == "% " + FIXED_DOCUMENT_METADATA
    assert resolve_tagging_plan(
        requested=True, enabled=True, compiler="lualatex", source=commented
    ).apply is True


def test_overlay_tagging_report_fails_closed():
    base = {"tagged": "no", "structure_tree": "missing"}
    applied_plan = TaggingPlan(requested=True, apply=True)
    assert overlay_tagging_report({**base, "tagged": "yes", "structure_tree": "present"}, applied_plan) == {
        "tagged": "yes",
        "structure_tree": "present",
        "tagging_status": "applied",
        "tagging_fallback_reason": None,
    }
    failed = overlay_tagging_report(base, applied_plan)
    assert failed["tagging_status"] == "fallback"
    assert failed["tagging_fallback_reason"] == "untagged_output"
    fallback = overlay_tagging_report(
        base, TaggingPlan(requested=True, fallback_reason="feature_disabled")
    )
    assert fallback["tagging_status"] == "fallback"
    assert fallback["tagging_fallback_reason"] == "feature_disabled"
    assert overlay_tagging_report({"tagged": "yes"}, TaggingPlan())["tagging_status"] == "not_requested"


def _run_worker_compile(
    tmp_path,
    monkeypatch,
    *,
    compile_settings: dict | None,
    compiler: str = "lualatex",
    enabled: bool = True,
    pdf_bytes: bytes = TAGGED_PDF,
    probe_result: tuple[bool, str] = (True, ""),
    metadata: dict | None = None,
    restore_result: dict | None = None,
    cache_key: str | None = None,
):
    import app.workers.latex_worker as lw

    job_id = f"tagged-{uuid.uuid4().hex[:10]}"
    calls: dict = {"probe": [], "compiled_source": None, "publish_result": [], "events": []}
    queue = SimpleNamespace(exists=lambda _: False, get=lambda _key: None)
    monkeypatch.setattr(lw.settings, "TEMP_DIR", tmp_path)
    monkeypatch.setattr(lw.settings, "PDF_ACCESSIBILITY_TAGGED_PDF_ENABLED", enabled)
    monkeypatch.setattr(backend, "resolve_backend", lambda _c: RendererBackend("native", "test-assets", None))
    monkeypatch.setattr(lw, "assert_local_engine_allowed", lambda _: None)
    monkeypatch.setattr(lw, "compute_queue_wait_seconds", lambda _: None)
    monkeypatch.setattr(lw, "consume_cold_start_seconds", lambda: None)
    monkeypatch.setattr(lw, "get_worker_redis", lambda: queue)
    monkeypatch.setattr(lw, "admit_worker", lambda *_: True)
    monkeypatch.setattr(lw, "is_cancelled", lambda _: False)
    monkeypatch.setattr(lw, "record_compile_acquisition_sync", lambda *a, **k: None)
    monkeypatch.setattr(lw, "mark_compile_started_sync", lambda *a, **k: None)
    monkeypatch.setattr(lw, "release_compile_admission_sync", lambda *a, **k: None)
    monkeypatch.setattr(lw, "compile_cache_key", lambda *_: cache_key)
    monkeypatch.setattr(
        lw,
        "restore_compile_cache",
        lambda *a, **k: dict(restore_result) if restore_result is not None else None,
    )
    monkeypatch.setattr(lw.latex_service, "validate_latex_content", lambda _: True)
    monkeypatch.setattr(lw, "_persist_output_and_extract", lambda *a, **k: (pdf_bytes, "Hello World"))
    monkeypatch.setattr(lw, "record_compile", Mock())
    monkeypatch.setattr(lw, "cache_compile_log", Mock())
    monkeypatch.setattr(lw, "find_recorder_read_escape", lambda *a, **k: None)
    monkeypatch.setattr(passes, "find_recorder_read_escape", lambda *a, **k: None)
    monkeypatch.setattr(passes, "converge", lambda **k: None)
    monkeypatch.setattr(lw, "publish_verified_engine_log", Mock())
    monkeypatch.setattr(lw, "_resolve_compile_compiler_version", lambda *a, **k: "1.17.0")
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    monkeypatch.setattr(quality, "inspect_pdf_structure", _fake_structure)
    reconcile = Mock(return_value=CompilationPersistenceOutcome.SUCCESS)
    monkeypatch.setattr(lw, "reconcile_compilation_record", reconcile)
    monkeypatch.setattr(
        lw,
        "publish_job_result",
        lambda _job_id, result: calls["publish_result"].append(result) or True,
    )
    monkeypatch.setattr(
        lw,
        "publish_event",
        lambda _job_id, event_type, payload: calls["events"].append((event_type, payload)) or "event",
    )

    def fake_probe(**kwargs):
        calls["probe"].append(kwargs)
        return probe_result

    monkeypatch.setattr(lw, "_probe_tagged_pdf_candidate", fake_probe)

    def fake_start(_command, **_kwargs):
        job_dir = Path(tmp_path) / job_id
        main_file = (compile_settings or {}).get("main_file") or "resume.tex"
        calls["compiled_source"] = (job_dir / main_file).read_text(encoding="utf-8")
        if restore_result is not None:
            raise AssertionError("cache hit must not compile")
        (job_dir / "resume.pdf").write_bytes(pdf_bytes)
        (job_dir / "resume.log").write_text(
            "This is LuaHBTeX, Version 1.17.0 (TeX Live 2025)\n", encoding="utf-8"
        )
        return SimpleNamespace(
            stdout=io.BytesIO(b"Output written on resume.pdf (1 page, 123 bytes).\n"),
            returncode=0,
            wait=Mock(),
            kill=Mock(),
            poll=lambda: 0,
        )

    monkeypatch.setattr(backend, "start_engine_process", fake_start)
    result = lw.compile_latex_task.run(
        VALID_LATEX,
        job_id=job_id,
        compiler=compiler,
        user_plan="free",
        timeout_seconds=30,
        compile_settings=compile_settings,
        metadata={"skip_auto_save": True, **(metadata or {})},
    )
    return result, calls, reconcile


def test_worker_tagged_compile_applied(tmp_path, monkeypatch):
    result, calls, reconcile = _run_worker_compile(
        tmp_path,
        monkeypatch,
        compile_settings={"tagged_pdf": True},
        pdf_bytes=TAGGED_PDF,
        probe_result=(True, ""),
    )
    assert result["success"] is True
    assert calls["probe"] and calls["probe"][0]["latex_content"].splitlines()[0] == FIXED_DOCUMENT_METADATA
    assert calls["compiled_source"].splitlines()[0] == FIXED_DOCUMENT_METADATA
    accessibility = result["pdf_accessibility"]
    assert accessibility["tagging_status"] == "applied"
    assert accessibility["tagging_fallback_reason"] is None
    assert accessibility["tagged"] == "yes"
    assert accessibility["structure_tree"] == "present"
    reconcile.assert_called_once()
    assert reconcile.call_args.kwargs["accessibility_report"] == accessibility


def test_worker_tagged_guard_fallback_never_probes_or_injects(tmp_path, monkeypatch):
    result, calls, _ = _run_worker_compile(
        tmp_path,
        monkeypatch,
        compile_settings={"tagged_pdf": True},
        compiler="pdflatex",
    )
    assert result["success"] is True
    assert calls["probe"] == []
    assert FIXED_DOCUMENT_METADATA not in calls["compiled_source"]
    accessibility = result["pdf_accessibility"]
    assert accessibility["tagging_status"] == "fallback"
    assert accessibility["tagging_fallback_reason"] == "unsupported_compiler"

    result, calls, _ = _run_worker_compile(
        tmp_path,
        monkeypatch,
        compile_settings={"tagged_pdf": True},
        enabled=False,
    )
    assert calls["probe"] == []
    assert result["pdf_accessibility"]["tagging_status"] == "fallback"
    assert result["pdf_accessibility"]["tagging_fallback_reason"] == "feature_disabled"

    result, calls, _ = _run_worker_compile(
        tmp_path,
        monkeypatch,
        compile_settings={"tagged_pdf": True, "draft_mode": True},
    )
    assert calls["probe"] == []
    assert result["pdf_accessibility"]["tagging_fallback_reason"] == "draft_mode"


def test_worker_preflight_failure_falls_back_to_untagged_compile(tmp_path, monkeypatch):
    result, calls, reconcile = _run_worker_compile(
        tmp_path,
        monkeypatch,
        compile_settings={"tagged_pdf": True},
        pdf_bytes=TAGGED_PDF,
        probe_result=(False, "Tagged PDF preflight output is not tagged"),
    )
    assert result["success"] is True
    assert len(calls["probe"]) == 1
    assert calls["probe"][0]["latex_content"].splitlines()[0] == FIXED_DOCUMENT_METADATA
    # Only the final main compile source is published/compiled, without metadata.
    assert FIXED_DOCUMENT_METADATA not in calls["compiled_source"]
    assert calls["compiled_source"].splitlines()[0] == r"\documentclass{article}"
    assert len(calls["publish_result"]) == 1
    assert all(event_type != "job.failed" for event_type, _ in calls["events"])
    accessibility = result["pdf_accessibility"]
    assert accessibility["tagging_status"] == "fallback"
    assert accessibility["tagging_fallback_reason"] == "preflight_failed"
    reconcile.assert_called_once()


def test_worker_untagged_output_after_preflight_is_fail_closed(tmp_path, monkeypatch):
    result, calls, _ = _run_worker_compile(
        tmp_path,
        monkeypatch,
        compile_settings={"tagged_pdf": True},
        pdf_bytes=UNTAGGED_PDF,
        probe_result=(True, ""),
    )
    assert result["success"] is True
    assert FIXED_DOCUMENT_METADATA in calls["compiled_source"]
    accessibility = result["pdf_accessibility"]
    assert accessibility["tagging_status"] == "fallback"
    assert accessibility["tagging_fallback_reason"] == "untagged_output"
    assert accessibility["tagged"] == "no"


def test_worker_cache_hit_reinspection_preserves_tagging_context(tmp_path, monkeypatch):
    for pdf_bytes, expected_status, expected_reason in [
        (TAGGED_PDF, "applied", None),
        (UNTAGGED_PDF, "fallback", "untagged_output"),
    ]:
        result, calls, _ = _run_worker_compile(
            tmp_path,
            monkeypatch,
            compile_settings={"tagged_pdf": True},
            pdf_bytes=pdf_bytes,
            restore_result={
                "success": True,
                "page_count": 1,
                "compiler": "lualatex",
                "compiler_version": "1.17.0",
                "_pdf_bytes": pdf_bytes,
            },
            cache_key="cache-key",
        )
        assert result["success"] is True
        assert calls["probe"] == []
        accessibility = result["pdf_accessibility"]
        assert accessibility["tagging_status"] == expected_status
        assert accessibility["tagging_fallback_reason"] == expected_reason


def test_compile_cache_key_differs_for_tagged_setting(monkeypatch):
    monkeypatch.setattr(backend, "resolve_backend", lambda _c: RendererBackend("native", "test-assets", None))
    plain = worker.compile_cache_key(VALID_LATEX, "lualatex", {"tagged_pdf": False}, "user:one")
    tagged = worker.compile_cache_key(VALID_LATEX, "lualatex", {"tagged_pdf": True}, "user:one")
    assert plain is not None and tagged is not None and plain != tagged


def test_admission_cache_parity_with_tagged_pdf(monkeypatch):
    monkeypatch.setattr(worker.settings, "PDF_ACCESSIBILITY_TAGGED_PDF_ENABLED", True)
    monkeypatch.setattr(admission_cache, "resolve_backend", lambda _c: RendererBackend("native", "test-assets", None))
    monkeypatch.setattr(backend, "resolve_backend", lambda _c: RendererBackend("native", "test-assets", None))
    kwargs = {
        "latex_content": VALID_LATEX,
        "user_id": "user-one",
        "compiler": "lualatex",
        "compile_settings": {"tagged_pdf": True},
        "metadata": {},
    }
    prepared = admission_cache.prepare_direct_request(kwargs)
    assert prepared is not None
    key, request = prepared
    injected = inject_tagging_metadata(VALID_LATEX)
    expected = worker.compile_cache_key(
        injected,
        "lualatex",
        {
            "tagged_pdf": True,
            "main_file": "resume.tex",
            "latexmk_flags": [],
            "halt_on_error": True,
        },
        "user:user-one",
    )
    assert key == expected
    assert request["render_source"] == injected
    assert request["settings"]["tagged_pdf"] is True

    plain = admission_cache.prepare_direct_request(
        {**kwargs, "compile_settings": {"tagged_pdf": False}}
    )
    assert plain is not None
    plain_key, plain_request = plain
    assert plain_key != key
    assert plain_request["render_source"] == VALID_LATEX

    preview = admission_cache.prepare_direct_request(
        {**kwargs, "metadata": {"preview": True}}
    )
    assert preview is not None
    preview_key, preview_request = preview
    assert preview_request["render_source"] == VALID_LATEX
    assert preview_request["settings"]["tagged_pdf"] is True
    assert preview_key != key


def test_orchestrator_forwards_tagged_setting_and_preserves_context(monkeypatch):
    monkeypatch.setattr(orchestrator.settings, "PDF_ACCESSIBILITY_TAGGED_PDF_ENABLED", True)
    queue = SimpleNamespace(exists=lambda _: False, get=lambda _key: None)
    reconcile = Mock(return_value=CompilationPersistenceOutcome.SUCCESS)
    monkeypatch.setattr(orchestrator, "get_worker_redis", lambda: queue)
    monkeypatch.setattr(orchestrator, "admit_worker", lambda *_: True)
    monkeypatch.setattr(orchestrator, "is_cancelled", lambda _: False)
    monkeypatch.setattr(orchestrator, "publish_event", Mock(return_value="event"))
    monkeypatch.setattr(orchestrator, "publish_job_result", Mock(return_value=True))
    monkeypatch.setattr(orchestrator, "reconcile_compilation_record", reconcile)
    monkeypatch.setattr(orchestrator, "remember_compile_cache", Mock())
    monkeypatch.setattr(orchestrator, "_run_llm_stage", lambda **_: (VALID_LATEX, [], 10, 0.1))
    monkeypatch.setattr(orchestrator, "_run_ats_stage", lambda **_: (75.0, {}))
    monkeypatch.setattr(
        "app.services.render_engine.artifacts.get_job_manifest", lambda *_: None
    )
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    monkeypatch.setattr(quality, "inspect_pdf_structure", _fake_structure)
    stage_calls = []

    def fake_stage(**kwargs):
        stage_calls.append(kwargs)
        kwargs["cache_context"]["tagging_plan"] = TaggingPlan(requested=True, apply=True)
        kwargs["cache_context"]["compiler"] = "lualatex"
        kwargs["cache_context"]["compiler_version"] = "1.17.0"
        kwargs["cache_context"]["engine_fingerprint"] = "test-assets"
        return True, 0.5, "", 1, TAGGED_PDF

    monkeypatch.setattr(orchestrator, "_run_latex_stage", fake_stage)

    result = orchestrator.optimize_and_compile_task.run(
        VALID_LATEX,
        job_description="role",
        job_id="combined-tagged-pdf",
        user_id=None,
        user_plan="free",
        user_api_key="test-key",
        compiler="lualatex",
        timeout_seconds=30,
        compile_settings={"tagged_pdf": True},
        metadata={"skip_auto_save": True},
    )
    assert result["success"] is True
    assert stage_calls and stage_calls[0]["tagged_pdf"] is True
    assert stage_calls[0]["compile_settings"]["tagged_pdf"] is True
    accessibility = result["pdf_accessibility"]
    assert accessibility["tagging_status"] == "applied"
    assert accessibility["tagged"] == "yes"
    reconcile.assert_called_once()


def test_orchestrator_latex_stage_injects_metadata_and_tagged_cache_key(monkeypatch):
    monkeypatch.setattr(orchestrator.settings, "PDF_ACCESSIBILITY_TAGGED_PDF_ENABLED", True)
    monkeypatch.setattr(backend, "resolve_backend", lambda _c: RendererBackend("native", "test-assets", None))
    monkeypatch.setattr(orchestrator.latex_service, "validate_latex_content", lambda _: True)
    monkeypatch.setattr(
        orchestrator,
        "_probe_tagged_pdf_candidate",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("cache hit must not probe")),
    )
    restore = MagicMock(return_value={"success": True, "page_count": 1, "_pdf_bytes": TAGGED_PDF})
    monkeypatch.setattr(orchestrator, "restore_compile_cache", restore)
    context: dict = {}
    result = orchestrator._run_latex_stage(
        "orchestrator-tagged-cache",
        VALID_LATEX,
        compiler="lualatex",
        tagged_pdf=True,
        compile_settings={"tagged_pdf": True},
        owner_scope="user:one",
        cache_context=context,
    )
    injected = inject_tagging_metadata(VALID_LATEX)
    expected = worker.compile_cache_key(
        injected,
        "lualatex",
        {
            "tagged_pdf": True,
            "main_file": "resume.tex",
            "latexmk_flags": [],
            "halt_on_error": True,
        },
        "user:one",
    )
    assert context["key"] == expected
    assert context["tagging_plan"].apply is True
    assert restore.call_args.args[0] == expected
    assert result == (True, 0.0, "", 1, TAGGED_PDF)


def test_orchestrator_latex_stage_preflight_failure_falls_back(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator.settings, "TEMP_DIR", tmp_path)
    monkeypatch.setattr(orchestrator.settings, "PDF_ACCESSIBILITY_TAGGED_PDF_ENABLED", True)
    monkeypatch.setattr(backend, "resolve_backend", lambda _c: RendererBackend("native", "test-assets", None))
    monkeypatch.setattr(orchestrator.latex_service, "validate_latex_content", lambda _: True)
    monkeypatch.setattr(orchestrator, "assert_local_engine_allowed", lambda _: None)
    monkeypatch.setattr(orchestrator, "native_engine_command", lambda _c, args, _dir: ["lualatex", *args])
    monkeypatch.setattr(orchestrator, "is_cancelled", lambda _: False)
    monkeypatch.setattr(orchestrator, "publish_event", Mock(return_value="event"))
    monkeypatch.setattr(orchestrator, "record_compile", Mock())
    monkeypatch.setattr(orchestrator, "cache_compile_log", Mock())
    monkeypatch.setattr(orchestrator, "cache_compile_output", lambda *a, **k: TAGGED_PDF)
    monkeypatch.setattr(orchestrator, "find_recorder_read_escape", lambda *a, **k: None)
    monkeypatch.setattr(orchestrator, "publish_verified_engine_log", Mock())
    monkeypatch.setattr(orchestrator, "get_worker_redis", lambda: SimpleNamespace(exists=lambda _: False))
    monkeypatch.setattr(orchestrator, "restore_compile_cache", lambda *a, **k: None)
    monkeypatch.setattr(passes, "converge", lambda **k: None)
    monkeypatch.setattr(backend, "close_engine_session", lambda _proc: None)
    job_id = "orchestrator-tag-fallback"
    captured: dict = {}

    def probe(**kwargs):
        captured["probe_source"] = kwargs["latex_content"]
        return False, "not tagged"

    def start(_command, **_kwargs):
        job_dir = Path(tmp_path) / job_id
        captured["compiled_source"] = (job_dir / "resume.tex").read_text(encoding="utf-8")
        (job_dir / "resume.pdf").write_bytes(TAGGED_PDF)
        (job_dir / "resume.log").write_text(
            "This is LuaHBTeX, Version 1.17.0 (TeX Live 2025)\n", encoding="utf-8"
        )
        return SimpleNamespace(
            stdout=io.BytesIO(b"Output written on resume.pdf (1 page, 123 bytes).\n"),
            returncode=0,
            wait=Mock(),
            kill=Mock(),
            poll=lambda: 0,
        )

    monkeypatch.setattr(orchestrator, "_probe_tagged_pdf_candidate", probe)
    monkeypatch.setattr(backend, "start_engine_process", start)
    context: dict = {}
    result = orchestrator._run_latex_stage(
        job_id,
        VALID_LATEX,
        compiler="lualatex",
        tagged_pdf=True,
        compile_settings={"tagged_pdf": True},
        cache_context=context,
    )
    assert result[0] is True
    assert captured["probe_source"].splitlines()[0] == FIXED_DOCUMENT_METADATA
    assert FIXED_DOCUMENT_METADATA not in captured["compiled_source"]
    assert context["tagging_plan"].tagging_status == "fallback"
    assert context["tagging_plan"].fallback_reason == "preflight_failed"


def test_bounded_result_payload_persists_tagging_fields_via_pydantic():
    report = {
        "schema_version": 1,
        "tagged": "yes",
        "structure_tree": "present",
        "pdfua_status": "not_validated",
        "validator": "none",
        "validator_version": None,
        "validator_flavour": None,
        "language": "en-US",
        "failure_reason": None,
        "tagging_status": "applied",
        "tagging_fallback_reason": None,
        "compiler": "lualatex",
        "compiler_version": "1.17.0",
        "engine_fingerprint": "oci:sha256:abc",
    }
    payload = bounded_result_payload("job-tagged", {"success": True, "pdf_accessibility": report})
    assert payload["pdf_accessibility"]["tagging_status"] == "applied"
    assert payload["pdf_accessibility"]["tagging_fallback_reason"] is None

    broken = bounded_result_payload(
        "job-broken",
        {
            "success": True,
            "pdf_accessibility": {
                **report,
                "tagged": "no",
                "structure_tree": "missing",
                "tagging_status": "applied",
            },
        },
    )
    assert "pdf_accessibility" not in broken


def test_health_response_exposes_tagged_pdf_capability():
    from app.api import routes
    from app.core.config import Settings
    from app.models.schemas import HealthResponse

    assert Settings.model_fields["PDF_ACCESSIBILITY_TAGGED_PDF_ENABLED"].default is False
    assert HealthResponse(
        status="healthy", version="1", latex_available=True
    ).tagged_pdf_available is False
    source = Path(routes.__file__).read_text(encoding="utf-8")
    assert (
        'tagged_pdf_available=bool(getattr(settings, "PDF_ACCESSIBILITY_TAGGED_PDF_ENABLED", False))'
        in source
    )
    env_example = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    assert "PDF_ACCESSIBILITY_TAGGED_PDF_ENABLED=false" in env_example
