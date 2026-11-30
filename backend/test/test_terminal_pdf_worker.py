"""The terminal URL is attached only after durable commit, and only once."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import Mock

from app.workers import latex_worker as worker
from app.workers.latex_worker import LatexFinalizationResult


def _install_cache_path(monkeypatch, *, publish_result: bool):
    job_id = "terminal-url-cache-job"
    order: list[str] = []
    canonical = {
        "success": True, "job_id": job_id, "pdf_job_id": job_id,
        "artifact": {
            "artifact_id": "a" * 64, "source_sha256": "b" * 64,
            "pdf_sha256": "c" * 64, "pdf_size": 8,
            "preview_url": "/download/prior/preview/" + "a" * 64,
        },
    }
    queue = SimpleNamespace(exists=lambda _key: True, get=lambda _key: None)
    events = Mock()

    def finalize(*_args, **_kwargs):
        order.append("commit")
        return LatexFinalizationResult(True, canonical, terminal_status="completed")

    def attach(_redis, _job_id, result, **_kwargs):
        order.append("attach")
        result["pdf_url"] = "https://r2.example/terminal"
        result["pdf_url_expires_at"] = 123
        return result["pdf_url"]

    def store(_job_id, result):
        order.append("result")
        if publish_result:
            stored.append(result)
        return publish_result

    def publish(_job_id, event_type, payload):
        order.append(f"event:{event_type}")
        payloads.append((event_type, payload))
        return "1"

    stored: list[dict] = []
    payloads: list[tuple[str, dict]] = []
    monkeypatch.setattr(worker, "get_worker_redis", lambda: queue)
    monkeypatch.setattr(worker, "admit_worker", Mock(return_value=True))
    monkeypatch.setattr(worker, "current_owner_epoch", lambda _job_id: 7)
    monkeypatch.setattr(worker, "consume_cold_start_seconds", lambda: None)
    monkeypatch.setattr(worker, "compute_queue_wait_seconds", lambda _job_id: None)
    monkeypatch.setattr(worker, "is_cancelled", lambda _job_id: False)
    monkeypatch.setattr(worker, "compile_cache_key", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker, "restore_compile_cache", lambda *_args, **_kwargs: {
        **canonical, "cached": True, "_pdf_bytes": b"%PDF-1.4",
    })
    monkeypatch.setattr(worker, "begin_finalizing", Mock(return_value=True))
    monkeypatch.setattr(worker, "commit_latex_finalization", finalize)
    monkeypatch.setattr(worker, "attach_terminal_pdf_url", attach)
    monkeypatch.setattr(worker, "publish_job_result", store)
    monkeypatch.setattr(worker, "publish_event", publish)
    return job_id, order, stored, payloads


def test_pdf_url_is_attached_after_commit_and_before_the_terminal_event(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    job_id, order, stored, payloads = _install_cache_path(monkeypatch, publish_result=True)

    result = worker.compile_latex_task.run(
        r"\documentclass{article}\begin{document}Resume\end{document}",
        job_id=job_id, user_id="owner", compiler="pdflatex",
    )

    assert result["pdf_url"] == "https://r2.example/terminal"
    assert order.index("commit") < order.index("attach") < order.index("result")
    assert order.index("result") < order.index("event:job.completed")
    assert stored[0]["pdf_url"] == "https://r2.example/terminal"
    completed = [payload for kind, payload in payloads if kind == "job.completed"]
    assert completed[0]["pdf_url"] == "https://r2.example/terminal"
    assert completed[0]["pdf_url_expires_at"] == 123
    # The stable preview URL is still the manifest reference.
    assert result["artifact"]["preview_url"].startswith("/download/")
    assert "https://r2.example/terminal" not in caplog.text


def test_terminal_url_is_not_published_when_the_result_was_already_claimed(monkeypatch):
    job_id, _order, stored, payloads = _install_cache_path(monkeypatch, publish_result=False)

    result = worker.compile_latex_task.run(
        r"\documentclass{article}\begin{document}Resume\end{document}",
        job_id=job_id, user_id="owner", compiler="pdflatex",
    )

    # The local return still describes the cache hit, but no canonical result,
    # duplicate progress, or duplicate terminal payload carrying a URL is
    # appended to the already-terminal job stream.
    assert result["pdf_url"] == "https://r2.example/terminal"
    assert stored == []
    assert not any(kind == "job.completed" for kind, _ in payloads)
    assert not any("pdf_url" in payload for _, payload in payloads)
