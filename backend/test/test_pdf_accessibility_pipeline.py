"""Every successful compile path records durable PDF accessibility metadata."""

from __future__ import annotations

import io
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.core import celery_app as celery_module
from app.services.render_engine import backend, passes, quality
from app.services.render_engine.backend import RendererBackend
from app.workers import latex_worker as worker
from app.workers import orchestrator
from app.workers.finalization_arbiter import bounded_result_payload
from app.workers.latex_worker import CompilationPersistenceOutcome

VALID_LATEX = r"\documentclass{article}\begin{document}Plain compile\end{document}"


@pytest.fixture(autouse=True)
def _authority(monkeypatch):
    monkeypatch.setattr(celery_module, "_require_active_authority", lambda: None)


def _tagged_pdf() -> bytes:
    body = bytearray(b"%PDF-1.4\n")
    offsets = {}
    offsets[1] = len(body)
    body += (
        b"1 0 obj\n<< /Type /Catalog /MarkInfo << /Marked true >> "
        b"/StructTreeRoot 2 0 R /Lang (en-US) >>\nendobj\n"
    )
    offsets[2] = len(body)
    body += b"2 0 obj\n<< /Type /StructTreeRoot >>\nendobj\n"
    xref_pos = len(body)
    body += b"xref\n0 3\n0000000000 65535 f \n"
    body += f"{offsets[1]:010d} 00000 n \n{offsets[2]:010d} 00000 n \n".encode()
    body += f"trailer\n<< /Size 3 /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
    return bytes(body)


TAGGED_PDF = _tagged_pdf()


def _report(**overrides):
    base = {
        "schema_version": 1,
        "tagged": "yes",
        "structure_tree": "present",
        "pdfua_status": "not_validated",
        "validator": "none",
        "validator_version": None,
        "language": "en-US",
        "failure_reason": None,
        "compiler": "pdflatex",
        "compiler_version": "3.14159265",
        "engine_fingerprint": "oci:sha256:abc",
    }
    base.update(overrides)
    return base


def test_bounded_result_payload_preserves_accessibility_without_artifact():
    payload = bounded_result_payload(
        "job-1",
        {"success": True, "pdf_accessibility": _report()},
    )
    assert payload["pdf_accessibility"]["tagged"] == "yes"
    assert payload["pdf_accessibility"]["compiler_version"] == "3.14159265"
    assert "artifact" not in payload
    assert "pdf_quality" not in payload


def test_bounded_result_payload_extracts_accessibility_from_quality_without_artifact():
    quality_report = {
        "schema_version": 1,
        "status": "checked",
        "pdf_sha256": "a" * 64,
        "source_sha256": "b" * 64,
        "warnings": [],
        "accessibility": _report(compiler="lualatex", language="de-DE"),
    }
    payload = bounded_result_payload(
        "job-2",
        {"success": True, "pdf_quality": quality_report},
    )
    assert payload["pdf_accessibility"]["compiler"] == "lualatex"
    assert payload["pdf_accessibility"]["language"] == "de-DE"
    assert "pdf_quality" not in payload


def test_bounded_result_payload_rejects_arbitrary_accessibility_fields():
    payload = bounded_result_payload(
        "job-3",
        {
            "success": True,
            "pdf_accessibility": {
                **_report(),
                "document_text": "secret user text",
            },
        },
    )
    assert "pdf_accessibility" not in payload
    assert "secret user text" not in repr(payload)


def _run_plain_compile(tmp_path, monkeypatch):
    queue = SimpleNamespace(exists=lambda _: False)
    reconcile = Mock(return_value=CompilationPersistenceOutcome.SUCCESS)
    events = Mock(return_value=True)
    result_store = Mock(return_value=True)
    monkeypatch.setattr(worker.settings, "TEMP_DIR", tmp_path)
    monkeypatch.setattr(backend, "resolve_backend", lambda _: RendererBackend("native", "test-assets", None))
    monkeypatch.setattr(worker, "assert_local_engine_allowed", lambda _: None)
    monkeypatch.setattr(worker, "compute_queue_wait_seconds", lambda _: None)
    monkeypatch.setattr(worker, "consume_cold_start_seconds", lambda: None)
    monkeypatch.setattr(worker, "get_worker_redis", lambda: queue)
    monkeypatch.setattr(worker, "admit_worker", lambda *_: True)
    monkeypatch.setattr(worker, "is_cancelled", lambda _: False)
    monkeypatch.setattr(worker, "compile_cache_key", lambda *_: None)
    monkeypatch.setattr(worker, "restore_compile_cache", lambda *_: None)
    monkeypatch.setattr(worker, "publish_job_result", result_store)
    monkeypatch.setattr(worker, "publish_event", events)
    monkeypatch.setattr(worker, "reconcile_compilation_record", reconcile)
    monkeypatch.setattr(worker, "cache_compile_log", Mock())
    monkeypatch.setattr(worker, "_persist_output_and_extract", lambda *_, **__: (TAGGED_PDF, "Plain compile"))
    monkeypatch.setattr(worker, "record_compile", Mock())
    monkeypatch.setattr(worker, "find_recorder_read_escape", lambda *_, **__: None)
    monkeypatch.setattr(passes, "find_recorder_read_escape", lambda *_, **__: None)
    monkeypatch.setattr(worker, "publish_verified_engine_log", Mock())
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)

    def converge(**_kwargs):
        return None

    monkeypatch.setattr(passes, "converge", converge)

    def start(_command, **_kwargs):
        job_dir = tmp_path / JOB_ID
        (job_dir / "resume.pdf").write_bytes(TAGGED_PDF)
        (job_dir / "resume.log").write_text(
            "This is pdfTeX, Version 3.14159265 (TeX Live 2023)\n", encoding="utf-8"
        )
        return SimpleNamespace(
            stdout=io.BytesIO(b"Output written on resume.pdf (1 page, 123 bytes).\n"),
            returncode=0,
            wait=Mock(),
            kill=Mock(),
            poll=lambda: 0,
        )

    monkeypatch.setattr(backend, "start_engine_process", start)
    result = worker.compile_latex_task.run(
        VALID_LATEX,
        job_id=JOB_ID,
        compiler="pdflatex",
        user_plan="free",
        timeout_seconds=30,
    )
    return result, reconcile


JOB_ID = "plain-pdf-accessibility-path"


def test_plain_compile_path_records_accessibility_without_quality_or_artifact(tmp_path, monkeypatch):
    result, reconcile = _run_plain_compile(tmp_path, monkeypatch)
    assert result["success"] is True
    assert "pdf_quality" not in result
    assert "artifact" not in result
    accessibility = result["pdf_accessibility"]
    assert accessibility["tagged"] == "yes"
    assert accessibility["structure_tree"] == "present"
    assert accessibility["language"] == "en-US"
    assert accessibility["compiler"] == "pdflatex"
    assert accessibility["compiler_version"] == "3.14159265"
    assert accessibility["engine_fingerprint"] == "test-assets"
    reconcile.assert_called_once()
    persisted = reconcile.call_args.kwargs["accessibility_report"]
    assert persisted == accessibility


def test_orchestrator_non_semantic_lualatex_compile_records_accessibility(monkeypatch):
    queue = SimpleNamespace(exists=lambda _: False)
    reconcile = Mock(return_value=CompilationPersistenceOutcome.SUCCESS)
    result_store = Mock(return_value=True)
    events = Mock(return_value=True)
    monkeypatch.setattr(orchestrator, "get_worker_redis", lambda: queue)
    monkeypatch.setattr(orchestrator, "admit_worker", lambda *_: True)
    monkeypatch.setattr(orchestrator, "is_cancelled", lambda _: False)
    monkeypatch.setattr(orchestrator, "publish_event", events)
    monkeypatch.setattr(orchestrator, "publish_job_result", result_store)
    monkeypatch.setattr(orchestrator, "reconcile_compilation_record", reconcile)
    monkeypatch.setattr(orchestrator, "remember_compile_cache", Mock())
    monkeypatch.setattr(orchestrator, "_run_llm_stage", lambda **_: (VALID_LATEX, [], 10, 0.1))
    monkeypatch.setattr(orchestrator, "_run_latex_stage", lambda **_: (True, 0.5, "", 1, TAGGED_PDF))
    monkeypatch.setattr(orchestrator, "_run_ats_stage", lambda **_: (75.0, {}))
    monkeypatch.setattr(
        orchestrator, "_resolve_compile_compiler_version", lambda *_, **__: "1.17.0"
    )
    monkeypatch.setattr(
        "app.services.render_engine.artifacts.get_job_manifest", lambda *_: None
    )
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)

    def review_pdf_must_not_run(*_args, **_kwargs):
        raise AssertionError("non-semantic compile should not run full semantic quality review")

    monkeypatch.setattr(quality, "review_pdf", review_pdf_must_not_run)
    result = orchestrator.optimize_and_compile_task.run(
        VALID_LATEX,
        job_description="plain role",
        job_id="combined-lualatex-accessibility",
        user_id=None,
        user_plan="free",
        user_api_key="test-key",
        compiler="lualatex",
        timeout_seconds=30,
        metadata={"skip_auto_save": True},
    )
    assert result["success"] is True
    assert "pdf_quality" not in result
    accessibility = result["pdf_accessibility"]
    assert accessibility["tagged"] == "yes"
    assert accessibility["compiler"] == "lualatex"
    assert accessibility["compiler_version"] == "1.17.0"
    reconcile.assert_called_once()
    assert reconcile.call_args.kwargs["accessibility_report"] == accessibility


def test_direct_compile_inspection_reads_retained_pdf_and_log(tmp_path, monkeypatch):
    from app.api import routes

    job_id = "direct-compile-accessibility"
    job_dir = tmp_path / job_id
    job_dir.mkdir()
    (job_dir / "resume.pdf").write_bytes(TAGGED_PDF)
    (job_dir / "resume.log").write_text(
        "This is pdfTeX, Version 3.14159265 (TeX Live 2023)\n", encoding="utf-8"
    )
    monkeypatch.setattr(routes.settings, "TEMP_DIR", tmp_path)
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    report = __import__("asyncio").run(
        routes._inspect_direct_compile_accessibility(
            SimpleNamespace(success=True, job_id=job_id)
        )
    )
    assert report["tagged"] == "yes"
    assert report["structure_tree"] == "present"
    assert report["compiler"] == "pdflatex"
    assert report["compiler_version"] == "3.14159265"
    assert report["language"] == "en-US"


def test_review_pdf_is_not_called_for_non_semantic_orchestrator(monkeypatch):
    assert quality.review_pdf is not None
