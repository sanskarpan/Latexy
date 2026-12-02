"""Stage-span instrumentation contract for compile jobs (#2337)."""
from __future__ import annotations

import json
import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest

import app.workers.latex_worker as lw
from app.core import compile_spans
from app.core.compile_spans import CompileSpanCollector
from app.core.logging import JsonFormatter

VALID_LATEX = r"""
\documentclass[letterpaper,11pt]{article}
\begin{document}
Hello World
\end{document}
"""


class _BoundedSyncStream:
    def __init__(self, chunks: list[str | bytes]):
        self._payload = b"".join(
            chunk.encode() if isinstance(chunk, str) else chunk for chunk in chunks
        )

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = len(self._payload)
        chunk, self._payload = self._payload[:size], self._payload[size:]
        return chunk

    def close(self) -> None:
        pass


def _make_popen(returncode: int = 0, lines: list | None = None) -> MagicMock:
    mock_proc = MagicMock()
    mock_proc.returncode = returncode
    mock_proc.stdout = _BoundedSyncStream(lines if lines is not None else ["Compilation OK\n"])
    mock_proc.wait.return_value = None
    mock_proc.kill.return_value = None
    return mock_proc


@pytest.fixture(autouse=True)
def _celery_eager():
    from app.core.celery_app import celery_app

    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = True
    yield
    celery_app.conf.task_always_eager = False
    celery_app.conf.task_eager_propagates = False


@pytest.fixture(autouse=True)
def _native_backend(monkeypatch):
    monkeypatch.setenv("LATEXY_RENDER_BACKEND", "native")
    with patch("app.workers.latex_worker.docker_engine_available", return_value=False):
        yield


def _collector_extra(logger_mock: MagicMock) -> dict:
    calls = [call for call in logger_mock.info.call_args_list if call.args and call.args[0] == "compile_job_spans"]
    assert len(calls) == 1, "exactly one span line per compile invocation"
    return calls[0].kwargs["extra"]


def _span_names(extra: dict) -> set[str]:
    return {span["name"] for span in extra["spans"]}


class TestCollector:
    def test_emit_is_bounded_and_drops_private_values(self):
        collector = CompileSpanCollector().bind()
        try:
            with compile_spans.span(
                "r2_put",
                object_kind="pdf",
                bytes=12,
                source="\\documentclass{article}\\begin{document}secret",
                url="https://bucket.example/object?token=abc",
                user_id="private-user",
            ):
                pass
            with compile_spans.span("pdflatex_pass", pass_number=1):
                pass
            collector.set_context("pdflatex_passes", 2)
            collector.set_context("cache_hit", True)
        finally:
            collector.unbind()

        logger_mock = MagicMock()
        collector.emit(logger_mock, "job-1", outcome="success", queue_wait_seconds=1.5)
        extra = _collector_extra(logger_mock)

        assert extra["job_id"] == "job-1"
        assert extra["outcome"] == "success"
        assert extra["span_count"] == 2
        assert extra["pdflatex_passes"] == 2
        assert extra["cache_hit"] is True
        put = next(span for span in extra["spans"] if span["name"] == "r2_put")
        assert put["object_kind"] == "pdf"
        assert put["bytes"] == 12
        assert "source" not in put
        assert "url" not in put
        assert "user_id" not in put
        # The serialized form must not leak the rejected values either.
        encoded = json.dumps(extra)
        assert "documentclass" not in encoded
        assert "bucket.example" not in encoded
        assert "private-user" not in encoded

    def test_span_records_error_outcome_and_exception_type_only(self):
        collector = CompileSpanCollector().bind()
        try:
            with pytest.raises(ValueError, match="private source"):
                with compile_spans.span("r2_put", object_kind="pdf"):
                    raise ValueError("private source")
        finally:
            collector.unbind()
        spans, _, _ = collector.snapshot()
        assert spans[0]["outcome"] == "error"
        assert spans[0]["error"] == "ValueError"
        assert "private" not in json.dumps(spans)

    def test_unknown_span_name_is_ignored(self):
        collector = CompileSpanCollector().bind()
        try:
            with compile_spans.span("resume/private-job-id"):
                pass
        finally:
            collector.unbind()
        assert collector.snapshot()[0] == []

    def test_worker_thread_spans_join_the_submitting_collector(self):
        collector = CompileSpanCollector().bind()

        def _worker():
            with compile_spans.span("r2_head", object_kind="pdf"):
                return True

        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(compile_spans.with_active(_worker)).result()
        finally:
            collector.unbind()
        assert [span["name"] for span in collector.snapshot()[0]] == ["r2_head"]

    def test_json_formatter_serializes_span_line(self):
        record = logging.LogRecord(
            name="app.workers.latex_worker",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="compile_job_spans",
            args=(),
            exc_info=None,
        )
        record.job_id = "job-1"
        record.outcome = "success"
        record.span_count = 1
        record.spans = [{"name": "pdflatex_pass", "duration_ms": 12.5, "outcome": "success"}]
        record.pdflatex_passes = 2
        payload = json.loads(JsonFormatter().format(record))
        assert payload["message"] == "compile_job_spans"
        assert payload["span_count"] == 1
        assert payload["spans"][0]["name"] == "pdflatex_pass"
        assert payload["pdflatex_passes"] == 2

    def test_terminal_metrics_aggregate_fixed_spans_only(self):
        collector = CompileSpanCollector().bind()
        try:
            compile_spans.record("r2_put", 0.010, object_kind="pdf", source="secret")
            compile_spans.record("r2_put", 0.005, object_kind="manifest")
            compile_spans.record("finalize_durable_commit", 0.020)
            collector.set_context("pdflatex_passes", 2)
            metrics = compile_spans.terminal_metrics()
        finally:
            collector.unbind()
        assert metrics["stage_timings"] == {
            "finalize_durable_commit": 20.0,
            "r2_put": 15.0,
        }
        assert metrics["stage_span_count"] == 3
        assert metrics["pdflatex_passes"] == 2
        assert "secret" not in json.dumps(metrics)

    def test_terminal_event_carries_stage_timings(self):
        collector = CompileSpanCollector().bind()
        try:
            compile_spans.record("finalization_total", 0.25)
            collector.set_context("pdflatex_passes", 2)
            with patch("app.workers.latex_worker.publish_event", return_value="1-0") as publish:
                assert lw._publish_terminal_event("job-1", "job.completed", {"percent": 100}) == "1-0"
            payload = publish.call_args.args[2]
        finally:
            collector.unbind()
        assert payload["percent"] == 100
        assert payload["stage_timings"] == {"finalization_total": 250.0}
        assert payload["stage_span_count"] == 1
        assert payload["pdflatex_passes"] == 2


class TestCompileTaskSpans:
    def test_success_emits_stage_spans(self):
        job_id = str(uuid.uuid4())
        redis_mock = MagicMock()
        redis_mock.exists.return_value = False
        redis_mock.get.return_value = None

        with (
            patch("app.workers.latex_worker.admit_worker", return_value=True),
            patch("app.workers.latex_worker.get_worker_redis", return_value=redis_mock),
            patch("app.workers.latex_worker.latex_service.validate_latex_content", return_value=True),
            patch("app.workers.latex_worker.publish_event"),
            patch("app.workers.latex_worker.publish_job_result", return_value=True),
            patch(
                "app.workers.latex_worker.reconcile_compilation_record",
                return_value=lw.CompilationPersistenceOutcome.SUCCESS,
            ),
            patch("app.workers.latex_worker.cache_compile_output", return_value=b"%PDF-1.4"),
            patch("app.workers.latex_worker.subprocess.Popen", return_value=_make_popen(0)),
            patch("app.workers.latex_worker.shutil.which", return_value="/usr/bin/pdftotext"),
            patch("pathlib.Path.mkdir"),
            patch("pathlib.Path.write_text"),
            patch("pathlib.Path.exists", return_value=True),
            patch("pathlib.Path.stat", return_value=MagicMock(st_size=12345, st_mode=0)),
            patch("app.workers.latex_worker.logger") as logger_mock,
        ):
            result = lw.compile_latex_task(VALID_LATEX, job_id=job_id, compiler="pdflatex")
            extra = _collector_extra(logger_mock)

        assert result["success"] is True
        assert extra["outcome"] == "success"
        assert extra["pdflatex_passes"] >= 1
        assert {
            "worker_claim",
            "source_prepare_stage",
            "validation",
            "cache_lookup",
            "pdflatex_pass",
            "pdftotext",
            "terminal_publish",
        } <= _span_names(extra)

    def test_validation_failure_emits_spans_with_failure_outcome(self):
        job_id = str(uuid.uuid4())
        redis_mock = MagicMock()
        redis_mock.exists.return_value = False

        with (
            patch("app.workers.latex_worker.admit_worker", return_value=True),
            patch("app.workers.latex_worker.get_worker_redis", return_value=redis_mock),
            patch("app.workers.latex_worker.latex_service.validate_latex_content", return_value=False),
            patch("app.workers.latex_worker.publish_event"),
            patch("app.workers.latex_worker.publish_job_result", return_value=True),
            patch(
                "app.workers.latex_worker.reconcile_compilation_record",
                return_value=lw.CompilationPersistenceOutcome.SUCCESS,
            ),
            patch("app.workers.latex_worker.logger") as logger_mock,
        ):
            result = lw.compile_latex_task("not latex", job_id=job_id)

        extra = _collector_extra(logger_mock)
        assert result["success"] is False
        assert extra["outcome"] == "validation_error"
        assert {"worker_claim", "source_prepare_stage", "validation", "terminal_publish"} <= _span_names(extra)

    def test_admission_failure_still_emits_spans(self):
        job_id = str(uuid.uuid4())
        redis_mock = MagicMock()
        redis_mock.exists.return_value = False
        with (
            patch("app.workers.latex_worker.admit_worker", return_value=False),
            patch("app.workers.latex_worker.get_worker_redis", return_value=redis_mock),
            patch("app.workers.latex_worker.logger") as logger_mock,
        ):
            result = lw.compile_latex_task(VALID_LATEX, job_id=job_id)
        extra = _collector_extra(logger_mock)
        assert result["success"] is False
        assert extra["outcome"] == "admission_failed"
        assert _span_names(extra) == {"worker_claim"}
        # No stale collector may leak into the next task in this thread.
        assert compile_spans.current_collector() is None
