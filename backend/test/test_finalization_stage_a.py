"""Finalization stage A: overlap independent work without changing ordering."""
from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import app.workers.latex_worker as lw
from app.services.render_engine import artifacts, retention


@pytest.fixture
def job_dir(tmp_path: Path) -> Path:
    (tmp_path / "resume.pdf").write_bytes(b"%PDF-1.4 test")
    return tmp_path


def _barrier_pair():
    return threading.Barrier(2, timeout=5)


def test_pdftotext_overlaps_output_upload(job_dir, monkeypatch):
    barrier = _barrier_pair()
    seen: list[str] = []
    lock = threading.Lock()

    def upload(*args, **kwargs):
        barrier.wait()
        with lock:
            seen.append("upload")
        return b"%PDF-persisted"

    def extract(pdf_file, job_id):
        barrier.wait()
        with lock:
            seen.append("extract")
        return "resume text"

    monkeypatch.setattr(lw, "cache_compile_output", upload)
    monkeypatch.setattr(lw, "_extract_pdf_text", extract)

    pdf, text = lw._persist_output_and_extract(
        "job",
        job_dir,
        job_dir / "resume.pdf",
        prepared_render_request=None,
        page_count=1,
        stage_a=True,
    )

    assert pdf == b"%PDF-persisted"
    assert text == "resume text"
    assert sorted(seen) == ["extract", "upload"]


def test_stage_a_flag_restores_serial_order(job_dir, monkeypatch):
    monkeypatch.setenv("LATEXY_FINALIZE_STAGE_A", "0")
    seen: list[str] = []

    monkeypatch.setattr(lw, "cache_compile_output", lambda *a, **k: seen.append("upload") or b"pdf")
    monkeypatch.setattr(lw, "_extract_pdf_text", lambda *a, **k: seen.append("extract") or "text")

    pdf, text = lw._persist_output_and_extract(
        "job",
        job_dir,
        job_dir / "resume.pdf",
        prepared_render_request=None,
        page_count=1,
    )

    assert pdf == b"pdf"
    assert text == "text"
    assert seen == ["extract", "upload"]


def test_upload_failure_joins_extraction_before_raising(job_dir, monkeypatch):
    upload_failed = threading.Event()
    extraction_joined = threading.Event()

    def upload(*args, **kwargs):
        upload_failed.set()
        raise OSError("storage unavailable")

    def extract(pdf_file, job_id):
        assert upload_failed.wait(timeout=5)
        extraction_joined.set()
        return "late text"

    monkeypatch.setattr(lw, "cache_compile_output", upload)
    monkeypatch.setattr(lw, "_extract_pdf_text", extract)

    with pytest.raises(OSError, match="storage unavailable"):
        lw._persist_output_and_extract(
            "job",
            job_dir,
            job_dir / "resume.pdf",
            prepared_render_request=None,
            page_count=1,
            stage_a=True,
        )
    assert extraction_joined.is_set()


def test_geometry_overlaps_binary_uploads(tmp_path, monkeypatch):
    barrier = _barrier_pair()
    (tmp_path / "resume.pdf").write_bytes(b"%PDF-1.4 geometry")

    def put_binaries(scope, pdf_bytes, synctex_bytes):
        barrier.wait()
        pdf = artifacts.ObjectRef(
            key=artifacts.binary_key(scope, artifacts.sha256(pdf_bytes), "pdf"),
            sha256=artifacts.sha256(pdf_bytes),
            size=len(pdf_bytes),
            media_type="application/pdf",
        )
        return pdf, None

    def extract_geometry(pdf_file, document, *, pdf_sha256, branch):
        barrier.wait()
        return {
            "schema_version": 1,
            "source_sha256": document["source_sha256"],
            "pdf_sha256": pdf_sha256,
            "document_id": document.get("document_id"),
            "content_revision": document.get("content_revision"),
            "branch": branch,
            "pages": [],
            "boxes": [],
            "omissions": [],
        }

    source = "raw source"
    request = {
        "source": source,
        "render_source": source,
        "settings": {},
        "owner_scope": "user:one",
        "compiler": "pdflatex",
        "engine_fingerprint": "test",
        "document_id": "resume",
        "content_revision": 2,
        "source_document": {
            "source_sha256": artifacts.sha256(source),
            "document_id": "resume",
            "content_revision": 2,
            "nodes": [],
        },
    }
    monkeypatch.setenv("LATEXY_FINALIZE_STAGE_A", "1")
    monkeypatch.setattr(artifacts, "_put_render_binaries", put_binaries)
    monkeypatch.setattr(
        "app.services.render_engine.geometry.extract_geometry", extract_geometry
    )
    monkeypatch.setattr(artifacts.storage_service, "upload_immutable_bytes", lambda *a, **k: None)
    monkeypatch.setattr(artifacts, "bind_manifest", lambda *a, **k: "bound")

    from app.workers import job_lifecycle

    monkeypatch.setattr(job_lifecycle, "write_owned_artifacts", lambda *a, **k: True)
    job_lifecycle.set_current_capability("job", "owner", 1)
    try:
        result = artifacts.persist_render(
            MagicMock(), "job", tmp_path, request, b"%PDF-1.4 geometry", page_count=1
        )
    finally:
        job_lifecycle.clear_current_owner("job")

    assert result == "bound"


def test_persist_render_marks_fresh_uploads_for_head_skip(tmp_path, monkeypatch):
    (tmp_path / "resume.pdf").write_bytes(b"%PDF-1.4 fresh")
    captured: dict = {}

    def put_binaries(scope, pdf_bytes, synctex_bytes):
        return (
            artifacts.ObjectRef(
                key=artifacts.binary_key(scope, artifacts.sha256(pdf_bytes), "pdf"),
                sha256=artifacts.sha256(pdf_bytes),
                size=len(pdf_bytes),
                media_type="application/pdf",
            ),
            None,
        )

    def bind_manifest_capture(*args, **kwargs):
        captured.update(kwargs)
        return "bound"

    request = {
        "source": "raw source",
        "render_source": "raw source",
        "settings": {},
        "owner_scope": "user:one",
        "compiler": "pdflatex",
        "engine_fingerprint": "test",
    }
    monkeypatch.setattr(artifacts, "_put_render_binaries", put_binaries)
    monkeypatch.setattr(artifacts, "bind_manifest", bind_manifest_capture)
    monkeypatch.setattr(artifacts.storage_service, "upload_immutable_bytes", lambda *a, **k: None)

    from app.workers import job_lifecycle

    monkeypatch.setattr(job_lifecycle, "write_owned_artifacts", lambda *a, **k: True)
    job_lifecycle.set_current_capability("job", "owner", 1)
    try:
        result = artifacts.persist_render(
            MagicMock(), "job", tmp_path, request, b"%PDF-1.4 fresh", page_count=1
        )
    finally:
        job_lifecycle.clear_current_owner("job")

    assert result == "bound"
    pdf_ref = put_binaries(artifacts.sha256("user:one"), b"%PDF-1.4 fresh", None)[0]
    assert captured["fresh_keys"] == {pdf_ref.key}


def test_manifest_registration_heads_only_binary_objects():
    from app.services.render_engine.artifacts import parse_manifest

    raw = {
        "schema_version": 1,
        "job_id": "job",
        "owner_scope_sha256": "a" * 64,
        "owner_token_sha256": "b" * 64,
        "owner_epoch": 1,
        "owner_scope_kind": "user",
        "created_at": 1,
        "expires_at": 2,
        "source_sha256": "c" * 64,
        "render_source_sha256": "d" * 64,
        "settings_sha256": "e" * 64,
        "engine_fingerprint": "test",
        "renderer_epoch": "v1",
        "compiler": "pdflatex",
        "branch": "draft",
        "page_count": 1,
        "pdf": {
            "key": artifacts.binary_key("a" * 64, "f" * 64, "pdf"),
            "sha256": "f" * 64,
            "size": 10,
            "media_type": "application/pdf",
        },
    }
    raw["artifact_id"] = artifacts.sha256(
        artifacts.canonical_json({key: value for key, value in raw.items() if key != "artifact_id"})
    )
    # model_dump() normalizes optional fields, so hash exactly what the parser
    # will re-serialize rather than the hand-built dict.
    validated = artifacts.RenderManifest.model_validate(raw)
    normalized = {
        key: value for key, value in validated.model_dump().items() if key != "artifact_id"
    }
    raw["artifact_id"] = artifacts.sha256(artifacts.canonical_json(normalized))
    manifest = parse_manifest(raw)
    checks = retention.registration_object_checks(manifest)
    assert checks == [(manifest.pdf.key, manifest.pdf.size)]
    assert retention.registration_object_checks(manifest, {manifest.pdf.key}) == []
    manifest_key = retention.manifest_key(manifest.owner_scope_sha256, manifest.artifact_id)
    assert all(key != manifest_key for key, _ in checks)


def test_storage_database_marker_is_written_once_per_process(monkeypatch):
    writes = []
    monkeypatch.setattr(retention, "_marker_written", None)
    monkeypatch.setattr(
        retention.storage_service,
        "upload_immutable_bytes",
        lambda *args, **kwargs: writes.append(args),
    )
    retention.ensure_storage_database()
    retention.ensure_storage_database()
    assert len(writes) == 1


def test_storage_database_marker_retries_after_failure(monkeypatch):
    writes = []
    attempts = {"count": 0}

    def upload(*args, **kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise OSError("storage unavailable")
        writes.append(args)

    monkeypatch.setattr(retention, "_marker_written", None)
    monkeypatch.setattr(retention.storage_service, "upload_immutable_bytes", upload)
    with pytest.raises(OSError):
        retention.ensure_storage_database()
    retention.ensure_storage_database()
    assert len(writes) == 1
