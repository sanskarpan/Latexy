"""Terminal presigned PDF links are short-lived, owner-scoped and additive."""
from __future__ import annotations

import time
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import boto3
import pytest
from botocore.config import Config

from app.core.config import settings
from app.services import storage_service
from app.services.render_engine import terminal_links
from app.services.render_engine.artifacts import sha256


def _artifact():
    return {
        "artifact_id": "a" * 64,
        "source_sha256": "b" * 64,
        "pdf_sha256": "c" * 64,
        "pdf_size": 1234,
        "preview_url": "/download/job/preview/" + "a" * 64,
    }


def _manifest(*, owner_scope: str = "user:owner", expires_in: int = 3600):
    return SimpleNamespace(
        artifact_id="a" * 64,
        source_sha256="b" * 64,
        owner_scope_sha256=sha256(owner_scope),
        expires_at=int(time.time()) + expires_in,
        pdf=SimpleNamespace(
            sha256="c" * 64,
            size=1234,
            key="render-artifacts/v1/scope/pdf/" + "c" * 64 + ".pdf",
        ),
    )


def test_attach_terminal_pdf_url_presigns_the_committed_manifest(monkeypatch):
    manifest = _manifest()
    monkeypatch.setattr(terminal_links, "get_job_manifest", lambda _redis, _job_id: manifest)
    presign = MagicMock(return_value="https://r2.example/object?X-Amz-Expires=300")
    monkeypatch.setattr(storage_service, "generate_presigned_url", presign)
    result = {"success": True, "artifact": _artifact()}

    url = terminal_links.attach_terminal_pdf_url(
        MagicMock(), "job-id", result, owner_scope="user:owner", ttl=300,
    )

    assert url == "https://r2.example/object?X-Amz-Expires=300"
    assert result["pdf_url"] == url
    assert result["pdf_url_expires_at"] == pytest.approx(int(time.time()) + 300, abs=2)
    presign.assert_called_once_with(manifest.pdf.key, ttl=300)
    # Stable identity fields are preserved, not replaced by the temporary URL.
    assert result["artifact"]["preview_url"].startswith("/download/")


@pytest.mark.parametrize(
    "case",
    ["owner_mismatch", "expired", "artifact_mismatch", "missing_artifact"],
)
def test_attach_terminal_pdf_url_fails_closed(monkeypatch, case):
    manifest = _manifest()
    result = {"success": True, "artifact": _artifact()}
    owner_scope = "user:owner"
    if case == "owner_mismatch":
        owner_scope = "user:other"
    elif case == "expired":
        manifest = _manifest(expires_in=-1)
    elif case == "artifact_mismatch":
        result["artifact"] = {**result["artifact"], "pdf_sha256": "d" * 64}
    else:
        result.pop("artifact")
    monkeypatch.setattr(terminal_links, "get_job_manifest", lambda _redis, _job_id: manifest)
    presign = MagicMock()
    monkeypatch.setattr(storage_service, "generate_presigned_url", presign)

    assert terminal_links.attach_terminal_pdf_url(
        MagicMock(), "job-id", result, owner_scope=owner_scope, ttl=300,
    ) is None
    assert "pdf_url" not in result
    presign.assert_not_called()


def test_attach_terminal_pdf_url_uses_short_default_and_never_raises(monkeypatch):
    monkeypatch.setattr(terminal_links, "get_job_manifest", lambda _redis, _job_id: _manifest())
    monkeypatch.setattr(
        storage_service, "generate_presigned_url",
        MagicMock(side_effect=RuntimeError("storage unavailable")),
    )
    result = {"success": True, "artifact": _artifact()}

    assert terminal_links.attach_terminal_pdf_url(
        MagicMock(), "job-id", result, owner_scope="user:owner",
    ) is None
    assert "pdf_url" not in result
    assert settings.TERMINAL_PDF_URL_TTL_SECONDS == 300


def test_storage_presign_url_encodes_the_requested_expiry(monkeypatch):
    client = boto3.client(
        "s3",
        endpoint_url="https://r2.example",
        aws_access_key_id="test-access",
        aws_secret_access_key="test-secret",
        region_name="us-east-1",
        config=Config(signature_version="s3v4"),
    )
    monkeypatch.setattr(storage_service, "_client", client)

    url = storage_service.generate_presigned_url(
        "render-artifacts/v1/scope/pdf/object.pdf", ttl=300,
    )

    parsed = urlparse(url)
    assert parsed.path.endswith("/render-artifacts/v1/scope/pdf/object.pdf")
    assert parse_qs(parsed.query)["X-Amz-Expires"] == ["300"]


def test_terminal_pdf_link_fields_only_exposes_valid_values():
    assert terminal_links.terminal_pdf_link_fields({}) == {}
    assert terminal_links.terminal_pdf_link_fields({
        "pdf_url": "https://example", "pdf_url_expires_at": 123,
    }) == {"pdf_url": "https://example", "pdf_url_expires_at": 123}
    assert terminal_links.terminal_pdf_link_fields({
        "pdf_url": "", "pdf_url_expires_at": True,
    }) == {}


async def test_completed_job_state_exposes_stored_pdf_url(client):
    from app.core.redis import get_redis_client

    job_id = str(uuid.uuid4())
    redis = await get_redis_client()
    await redis.set(
        f"latexy:job:{job_id}:meta",
        '{"job_id": "%s", "user_id": null, "job_type": "latex_compilation"}' % job_id,
        ex=60,
    )
    await redis.set(
        f"latexy:job:{job_id}:state",
        '{"status": "completed", "stage": "done", "percent": 100, "last_updated": 1}',
        ex=60,
    )
    await redis.set(
        f"latexy:job:{job_id}:result",
        '{"success": true, "pdf_url": "https://r2.example/terminal", '
        '"pdf_url_expires_at": 123}',
        ex=60,
    )

    response = await client.get(f"/jobs/{job_id}/state")

    assert response.status_code == 200
    body = response.json()
    assert body["pdf_url"] == "https://r2.example/terminal"
    assert body["pdf_url_expires_at"] == 123


def test_duplicate_terminal_event_never_exposes_a_second_pdf_url():
    import os
    from unittest.mock import patch

    import redis

    from app.workers.event_publisher import publish_event, publish_job_result
    from app.workers.job_lifecycle import (
        begin_dispatch,
        claim_worker,
        clear_current_owner,
        lifecycle_key,
        mark_dispatch_accepted,
        set_current_capability,
    )

    queue_redis = redis.from_url(os.environ.get("TEST_REDIS_URL", "redis://localhost:6380/15"))
    job_id = f"terminal-pdf-url-duplicate-{uuid.uuid4()}"
    stream = f"latexy:stream:{job_id}"
    try:
        assert begin_dispatch(queue_redis, job_id)
        assert mark_dispatch_accepted(queue_redis, job_id)
        assert claim_worker(queue_redis, job_id, "worker-a")
        epoch = int(queue_redis.hget(lifecycle_key(job_id), "epoch"))
        set_current_capability(job_id, "worker-a", epoch)
        with patch("app.workers.event_publisher.get_worker_redis", return_value=queue_redis):
            assert publish_job_result(job_id, {
                "success": True, "job_id": job_id,
                "pdf_url": "https://r2.example/first", "pdf_url_expires_at": 123,
            })
            assert publish_event(job_id, "job.completed", {
                "stage": "done", "pdf_url": "https://r2.example/first",
                "pdf_url_expires_at": 123,
            })
            assert publish_event(job_id, "job.completed", {
                "stage": "duplicate", "pdf_url": "https://r2.example/second",
                "pdf_url_expires_at": 456,
            }) == ""

        import json

        events = [entry for _, entry in queue_redis.xrange(stream)]
        assert [entry[b"type"] for entry in events] == [b"job.completed"]
        payload = json.loads(events[0][b"payload"])
        assert payload["pdf_url"] == "https://r2.example/first"
        assert payload["pdf_url_expires_at"] == 123
    finally:
        clear_current_owner(job_id)
        queue_redis.delete(
            lifecycle_key(job_id), f"latexy:job:{job_id}:result",
            f"latexy:job:{job_id}:seq", f"latexy:job:{job_id}:state", stream,
        )
        queue_redis.close()


async def test_durable_result_recovery_keeps_the_fast_transport_pdf_url(
    client, db_session, auth_headers,
):
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import text

    from app.core.redis import get_redis_client
    from app.database.models import JobFinalization

    token = auth_headers["Authorization"].split()[-1]
    user_id = (await db_session.execute(
        text('SELECT "userId" FROM session WHERE token = :token'), {"token": token},
    )).scalar_one()
    job_id = str(uuid.uuid4())
    db_session.add(JobFinalization(
        id=str(uuid.uuid4()), job_id=job_id, user_id=user_id,
        job_type="latex_compilation", state="completed", terminal_result="completed",
        owner_token="recovery", owner_epoch=1,
        result_payload={"success": True, "job_id": job_id, "pdf_job_id": job_id},
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    ))
    await db_session.commit()
    redis = await get_redis_client()
    await redis.set(
        f"latexy:job:{job_id}:meta",
        '{"job_id": "%s", "user_id": "%s", "job_type": "latex_compilation"}'
        % (job_id, user_id),
        ex=60,
    )
    await redis.set(
        f"latexy:job:{job_id}:result",
        '{"success": true, "job_id": "%s", "pdf_url": "https://r2.example/recovered", '
        '"pdf_url_expires_at": 123}' % job_id,
        ex=60,
    )
    try:
        response = await client.get(f"/jobs/{job_id}/result", headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert body["result"]["pdf_url"] == "https://r2.example/recovered"
        assert body["result"]["pdf_url_expires_at"] == 123
    finally:
        await redis.delete(
            f"latexy:job:{job_id}:meta", f"latexy:job:{job_id}:result",
        )
        from sqlalchemy import delete as sa_delete

        await db_session.execute(sa_delete(JobFinalization).where(JobFinalization.job_id == job_id))
        await db_session.commit()


async def test_failed_job_state_never_exposes_a_stale_pdf_url(client):
    from app.core.redis import get_redis_client

    job_id = str(uuid.uuid4())
    redis = await get_redis_client()
    await redis.set(
        f"latexy:job:{job_id}:meta",
        '{"job_id": "%s", "user_id": null, "job_type": "latex_compilation"}' % job_id,
        ex=60,
    )
    await redis.set(
        f"latexy:job:{job_id}:state",
        '{"status": "failed", "stage": "compile", "percent": 100, "last_updated": 1}',
        ex=60,
    )
    await redis.set(
        f"latexy:job:{job_id}:result",
        '{"success": false, "pdf_url": "https://r2.example/stale"}',
        ex=60,
    )

    response = await client.get(f"/jobs/{job_id}/state")

    assert response.status_code == 200
    body = response.json()
    assert body["pdf_url"] is None
    assert body["pdf_url_expires_at"] is None
