"""Finalization residuals: one transaction, one upload, one terminal outcome.

The stage-A manifest already proves artifact existence, so the finalization
commit must not open a preflight connection or upload the same PDF again. The
legacy/no-manifest path keeps the preflight guard because it uploads bytes.
"""
from __future__ import annotations

import asyncio
import hashlib
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select

import app.workers.latex_worker as lw
from app.core import compile_spans
from app.database.models import Compilation, JobFinalization
from app.services.render_engine import artifacts
from app.services.storage_service import compilation_pdf_key

from .test_worker_typed_finalization import _cleanup, _seed


def _manifest(job_id: str, owner: str, user_id: str, pdf: bytes) -> artifacts.RenderManifest:
    scope = f"user:{user_id}"
    scope_hash = artifacts.sha256(scope)
    digest = artifacts.sha256(pdf)
    raw = {
        "schema_version": 1,
        "job_id": job_id,
        "owner_scope_sha256": scope_hash,
        "owner_token_sha256": artifacts.sha256(owner),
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
        "artifact_id": "0" * 64,
        "pdf": {
            "key": artifacts.binary_key(scope_hash, digest, "pdf"),
            "sha256": digest,
            "size": len(pdf),
            "media_type": "application/pdf",
        },
    }
    validated = artifacts.RenderManifest.model_validate(raw)
    normalized = {
        key: value for key, value in validated.model_dump().items() if key != "artifact_id"
    }
    raw["artifact_id"] = artifacts.sha256(artifacts.canonical_json(normalized))
    return artifacts.parse_manifest(raw)


def _redis_with_manifest(manifest: artifacts.RenderManifest | None) -> MagicMock:
    redis = MagicMock()
    redis.get.return_value = (
        artifacts.canonical_json(manifest.model_dump()).decode("utf-8")
        if manifest is not None
        else None
    )
    return redis


async def _attach_user(session_factory, job_id: str, user_id: str) -> None:
    """The manifest path requires the arbiter row to carry the owning user."""
    async with session_factory() as session:
        row = await session.scalar(
            select(JobFinalization).where(JobFinalization.job_id == job_id)
        )
        row.user_id = user_id
        await session.commit()


async def _finalize_with_spans(job_id, owner, result, pdf, compilation_time):
    """Run the blocking finalizer and capture its DB-connect stages."""
    collector = compile_spans.CompileSpanCollector().bind()
    try:
        outcome = await asyncio.to_thread(
            lw.commit_latex_finalization,
            job_id,
            owner,
            1,
            result,
            pdf,
            compilation_time,
        )
    finally:
        collector.unbind()
    spans, _, _ = collector.snapshot()
    stages = [
        span.get("stage")
        for span in spans
        if span.get("name") == "finalize_db_connect"
    ]
    return outcome, stages


@pytest.mark.asyncio
async def test_manifest_finalization_uses_one_transaction_and_no_second_upload(
    db_session_factory, monkeypatch
):
    job_id, owner, user_id, _ = await _seed(
        db_session_factory, with_compilation=True, with_resume=False
    )
    pdf = b"%PDF-1.4 residual"
    manifest = _manifest(job_id, owner, user_id, pdf)
    await _attach_user(db_session_factory, job_id, user_id)
    monkeypatch.setattr(lw, "get_worker_redis", lambda: _redis_with_manifest(manifest))
    monkeypatch.setattr(
        "app.services.storage_service.upload_compilation_pdf",
        MagicMock(side_effect=AssertionError("stage-A manifest must not be uploaded twice")),
    )
    try:
        outcome, stages = await _finalize_with_spans(
            job_id,
            owner,
            {"success": True, "job_id": job_id, "artifact": manifest.public()},
            pdf,
            0.3,
        )
        assert outcome
        assert stages == ["commit"], "manifest finalization must not open a preflight session"
        async with db_session_factory() as session:
            compilation = await session.scalar(
                select(Compilation).where(Compilation.job_id == job_id)
            )
            arbiter = await session.scalar(
                select(JobFinalization).where(JobFinalization.job_id == job_id)
            )
            assert compilation.status == "completed"
            assert compilation.pdf_path == manifest.pdf.key
            assert compilation.artifact_accepted is True
            assert arbiter.state == "completed"
    finally:
        await _cleanup(db_session_factory, job_id, user_id)


@pytest.mark.asyncio
async def test_legacy_finalization_uploads_exactly_once_with_preflight(
    db_session_factory, monkeypatch
):
    job_id, owner, user_id, _ = await _seed(
        db_session_factory, with_compilation=True, with_resume=False
    )
    pdf = b"%PDF-1.4 legacy"
    uploads: list[bytes] = []

    def upload(job: str, token: str, data: bytes):
        uploads.append(data)
        return compilation_pdf_key(job, token), hashlib.sha256(data).hexdigest()

    monkeypatch.setattr(lw, "get_worker_redis", lambda: _redis_with_manifest(None))
    monkeypatch.setattr("app.services.storage_service.upload_compilation_pdf", upload)
    try:
        outcome, stages = await _finalize_with_spans(
            job_id,
            owner,
            {"success": True, "job_id": job_id},
            pdf,
            0.3,
        )
        assert outcome
        assert uploads == [pdf]
        assert stages == ["preflight", "commit"], "legacy upload keeps its preflight guard"
        async with db_session_factory() as session:
            compilation = await session.scalar(
                select(Compilation).where(Compilation.job_id == job_id)
            )
            assert compilation.status == "completed"
            assert compilation.pdf_path == compilation_pdf_key(job_id, owner)
    finally:
        await _cleanup(db_session_factory, job_id, user_id)


@pytest.mark.asyncio
async def test_cancelled_manifest_job_skips_preflight_and_upload(
    db_session_factory, monkeypatch
):
    job_id, owner, user_id, _ = await _seed(
        db_session_factory, with_compilation=True, with_resume=False
    )
    pdf = b"%PDF-1.4 cancelled"
    manifest = _manifest(job_id, owner, user_id, pdf)
    await _attach_user(db_session_factory, job_id, user_id)
    async with db_session_factory() as session:
        row = await session.scalar(
            select(JobFinalization).where(JobFinalization.job_id == job_id)
        )
        row.state = "cancelled"
        row.terminal_result = "cancelled"
        row.cancel_requested = True
        await session.commit()
    monkeypatch.setattr(lw, "get_worker_redis", lambda: _redis_with_manifest(manifest))
    upload = MagicMock(side_effect=AssertionError("cancelled job must not upload"))
    monkeypatch.setattr("app.services.storage_service.upload_compilation_pdf", upload)
    try:
        outcome, stages = await _finalize_with_spans(
            job_id,
            owner,
            {"success": True, "job_id": job_id, "artifact": manifest.public()},
            pdf,
            0.3,
        )
        assert not outcome
        assert outcome.terminal_status == "cancelled"
        assert stages == ["commit"], "commit-only path must not pay for a preflight connection"
        upload.assert_not_called()
    finally:
        await _cleanup(db_session_factory, job_id, user_id)


@pytest.mark.asyncio
async def test_manifest_mismatch_fails_without_uploading(
    db_session_factory, monkeypatch
):
    job_id, owner, user_id, _ = await _seed(
        db_session_factory, with_compilation=True, with_resume=False
    )
    pdf = b"%PDF-1.4 expected"
    manifest = _manifest(job_id, owner, user_id, pdf)
    monkeypatch.setattr(lw, "get_worker_redis", lambda: _redis_with_manifest(manifest))
    upload = MagicMock(side_effect=AssertionError("mismatched artifact must not upload"))
    monkeypatch.setattr("app.services.storage_service.upload_compilation_pdf", upload)
    try:
        outcome = await asyncio.to_thread(
            lw.commit_latex_finalization,
            job_id,
            owner,
            1,
            {"success": True, "job_id": job_id, "artifact": manifest.public()},
            b"%PDF-1.4 different",
            0.3,
        )
        assert not outcome
        upload.assert_not_called()
        async with db_session_factory() as session:
            compilation = await session.scalar(
                select(Compilation).where(Compilation.job_id == job_id)
            )
            assert compilation.status == "failed"
            assert compilation.error_class == "storage"
    finally:
        await _cleanup(db_session_factory, job_id, user_id)
