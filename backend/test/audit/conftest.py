"""Shared local-only fixtures for the #2359 HTTP disposition audit.

These fixtures are opt-in (``RUN_HTTP_DISPOSITION_AUDIT=1``) so the ordinary
backend suite never depends on the audit worktree's long-lived test database.
"""

from __future__ import annotations

import os
import sys

import pytest
from httpx import ASGITransport, AsyncClient

from .fixture_factory import AuditFixtureFactory

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_HTTP_DISPOSITION_AUDIT") != "1",
    reason="set RUN_HTTP_DISPOSITION_AUDIT=1 to run the local #2359 sweep",
)


@pytest.fixture(scope="module")
async def audit_factory(db_session_factory, test_engine):
    if os.environ.get("RUN_HTTP_DISPOSITION_AUDIT") != "1":
        pytest.skip("set RUN_HTTP_DISPOSITION_AUDIT=1 to run the local #2359 sweep")
    factory = AuditFixtureFactory(db_session_factory)
    await factory.setup()
    try:
        yield factory
    finally:
        leftovers = await factory.cleanup()
        if any(value != 0 for value in leftovers.values()):
            raise AssertionError(f"#2359 fixture cleanup left rows behind: {leftovers}")


@pytest.fixture
async def audit_client(audit_factory, db_session_factory, test_application, monkeypatch):
    """ASGI client with a fresh DB session per request and all egress stubbed."""

    from app.database.connection import get_db

    async def _fresh_session():
        async with db_session_factory() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise

    test_application.dependency_overrides[get_db] = _fresh_session

    async def _fake_submit(*_args, **_kwargs):
        return f"audit2359-stub-{audit_factory.run_id}"

    # Direct imports of submit_async live in several API/worker modules.
    for module in list(sys.modules.values()):
        if getattr(module, "__name__", "").startswith("app.") and hasattr(module, "submit_async"):
            monkeypatch.setattr(module, "submit_async", _fake_submit, raising=False)

    import app.services.storage_service as storage

    monkeypatch.setattr(storage, "upload_bytes", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(storage, "upload_immutable_bytes", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(storage, "upload_compilation_pdf", lambda *a, **k: ("audit2359/key.pdf", "a" * 64), raising=False)
    monkeypatch.setattr(storage, "download_bytes", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(storage, "file_exists", lambda *a, **k: False, raising=False)
    monkeypatch.setattr(storage, "head_size", lambda *a, **k: 0, raising=False)
    monkeypatch.setattr(storage, "list_objects", lambda *a, **k: [], raising=False)
    monkeypatch.setattr(storage, "list_object_page", lambda *a, **k: ([], None), raising=False)
    monkeypatch.setattr(storage, "delete_object", lambda *a, **k: True, raising=False)
    monkeypatch.setattr(
        storage,
        "generate_presigned_url",
        lambda *a, **k: "https://example.test/audit2359.pdf",
        raising=False,
    )
    monkeypatch.setattr(storage, "probe", lambda *a, **k: (True, "audit2359-stub"), raising=False)

    import app.services.email_service as email_service

    async def _fake_send_email(*_args, **_kwargs):
        return {"id": f"audit2359-email-{audit_factory.run_id}", "accepted": True}

    monkeypatch.setattr(email_service.email_service, "send_email", _fake_send_email, raising=False)

    # Storage helpers imported by value into route modules.
    for module in list(sys.modules.values()):
        if not getattr(module, "__name__", "").startswith("app."):
            continue
        for name in (
            "upload_bytes",
            "upload_immutable_bytes",
            "download_bytes",
            "file_exists",
            "list_objects",
            "delete_object",
            "generate_presigned_url",
        ):
            if hasattr(module, name) and getattr(module, name).__module__ == storage.__name__:
                monkeypatch.setattr(module, name, getattr(storage, name), raising=False)

    async with AsyncClient(
        transport=ASGITransport(app=test_application), base_url="http://localhost"
    ) as client:
        from app.core.redis import redis_manager

        await redis_manager.init_redis()
        try:
            yield client
        finally:
            await redis_manager.close_redis()

    test_application.dependency_overrides.pop(get_db, None)
