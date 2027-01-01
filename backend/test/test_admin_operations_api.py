"""Admin operations attention queue and health aggregate."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import admin_operations_service, worker_health_service


async def _create_user(
    db: AsyncSession,
    *,
    role: str = "user",
    email: str | None = None,
) -> tuple[str, str]:
    user_id = str(uuid.uuid4())
    if email is None:
        email = f"test_ops_{user_id.replace('-', '')}@example.com"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, :name, :role, true, 'free', 'active', false)"
        ),
        {
            "id": user_id,
            "email": email,
            "name": "Operations User",
            "role": role,
        },
    )
    await db.commit()
    return user_id, email


async def _session_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"ops_sess_{uuid.uuid4().hex}"
    await db.execute(
        text(
            'INSERT INTO session (id, "userId", "expiresAt", token) '
            "VALUES (:id, :uid, :exp, :tok)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "exp": datetime.now(timezone.utc) + timedelta(days=1),
            "tok": token,
        },
    )
    await db.commit()
    return {"Authorization": f"Bearer {token}"}


async def _headers(db: AsyncSession, role: str = "admin") -> dict[str, str]:
    user_id, _ = await _create_user(db, role=role)
    return await _session_headers(db, user_id)


async def _create_tenant(
    db: AsyncSession,
    *,
    owner_id: str,
    slug: str,
    domain_verified_at: datetime | None,
    domain_expires_at: datetime | None,
    certificate_expires_at: datetime | None,
) -> str:
    tenant_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO tenants "
            "(id, slug, custom_domain, domain_verified_at, domain_expires_at, "
            "domain_certificate_expires_at, name, owner_id) "
            "VALUES (:id, :slug, :domain, :verified, :expires, :certificate, :name, :owner)"
        ),
        {
            "id": tenant_id,
            "slug": f"{slug}_{tenant_id.replace('-', '')[:10]}",
            "domain": f"{slug}-{tenant_id.replace('-', '')[:8]}.example.com",
            "verified": domain_verified_at,
            "expires": domain_expires_at,
            "certificate": certificate_expires_at,
            "name": "Operations Tenant",
            "owner": owner_id,
        },
    )
    await db.commit()
    return tenant_id


@pytest.fixture(autouse=True)
def _clear_health_cache():
    admin_operations_service.reset_admin_operations_cache()
    yield
    admin_operations_service.reset_admin_operations_cache()


@pytest.fixture
async def clean_domain_tenants(db_session: AsyncSession):
    """Domain tests assert exact coverage; other suites may leave tenants behind."""
    await db_session.execute(text("DELETE FROM tenants WHERE custom_domain IS NOT NULL"))
    await db_session.commit()
    yield
    await db_session.execute(text("DELETE FROM tenants WHERE custom_domain IS NOT NULL"))
    await db_session.commit()


async def test_attention_requires_admin(client: AsyncClient):
    response = await client.get("/admin/operations/attention")
    assert response.status_code == 401


async def test_attention_is_admin_only(client: AsyncClient, db_session: AsyncSession):
    headers = await _headers(db_session, "support")
    response = await client.get("/admin/operations/attention", headers=headers)
    assert response.status_code == 403


async def test_attention_aggregates_failures_without_pii(
    client: AsyncClient, db_session: AsyncSession
):
    admin_headers = await _headers(db_session, "admin")
    user_id, email = await _create_user(db_session)

    now = datetime.now(timezone.utc)
    await db_session.execute(
        text(
            "INSERT INTO billing_webhook_events "
            "(id, provider, event_id, event_type, payload_sha256, status, attempts, received_at) "
            "VALUES (:id, 'dodo', :event_id, 'payment.failed', :sha, 'failed', 1, :received)"
        ),
        {
            "id": str(uuid.uuid4()),
            "event_id": f"evt_{uuid.uuid4().hex}",
            "sha": "a" * 64,
            "received": now - timedelta(hours=2),
        },
    )
    await db_session.execute(
        text(
            "INSERT INTO subscriptions (id, user_id, provider, provider_subscription_id, "
            "plan_id, status, current_period_start, current_period_end) "
            "VALUES (:id, :uid, 'dodo', :provider_sub, 'pro', 'past_due', :start, :end)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "provider_sub": f"sub_{uuid.uuid4().hex[:12]}",
            "start": now - timedelta(days=2),
            "end": now + timedelta(days=28),
        },
    )
    await db_session.execute(
        text(
            "INSERT INTO payments (id, user_id, provider, provider_payment_id, "
            "amount, currency, status, created_at) "
            "VALUES (:id, :uid, 'dodo', :provider_payment, 59900, 'INR', 'failed', :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "provider_payment": f"pay_{uuid.uuid4().hex[:12]}",
            "created": now - timedelta(hours=3),
        },
    )
    await db_session.execute(
        text(
            "INSERT INTO compilations (id, job_id, status, created_at) "
            "VALUES (:id, :job_id, 'processing', :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "job_id": f"job_{uuid.uuid4().hex}",
            "created": now - timedelta(minutes=40),
        },
    )
    await db_session.commit()

    response = await client.get("/admin/operations/attention", headers=admin_headers)
    assert response.status_code == 200
    body = response.json()
    keys = {item["key"] for item in body["items"]}
    assert {"billing.webhooks", "billing.subscriptions", "billing.payments", "jobs.stuck"} <= keys

    webhook = next(item for item in body["items"] if item["key"] == "billing.webhooks")
    assert webhook["count"] >= 1
    assert webhook["severity"] == "critical"
    assert webhook["owner"] == "Billing"
    assert webhook["href"].startswith("/admin?tab=billing")
    assert "webhook_status=failed" in webhook["href"]
    assert "acknowledged=false" in webhook["href"]
    subscriptions = next(item for item in body["items"] if item["key"] == "billing.subscriptions")
    assert "subscription_status=past_due" in subscriptions["href"]
    payments = next(item for item in body["items"] if item["key"] == "billing.payments")
    assert "payment_status=failed" in payments["href"]
    stuck = next(item for item in body["items"] if item["key"] == "jobs.stuck")
    assert "job_status=processing" in stuck["href"]
    assert "#admin-job-queue" in stuck["href"]
    assert email not in response.text
    assert "provider_payment" not in response.text
    assert all(source["status"] in {"ok", "partial", "unavailable"} for source in body["sources"])
    domains = next(source for source in body["sources"] if source["key"] == "domains.custom")
    assert domains["status"] in {"ok", "partial"}
    assert domains["metadata_status"] in {"complete", "partial", "unknown"}


async def test_attention_reports_expiring_domains_with_filtered_links(
    client: AsyncClient, db_session: AsyncSession, clean_domain_tenants
):
    admin_headers = await _headers(db_session, "admin")
    owner_id, _ = await _create_user(db_session)
    now = datetime.now(timezone.utc)
    await _create_tenant(
        db_session,
        owner_id=owner_id,
        slug="expiring",
        domain_verified_at=now - timedelta(days=30),
        domain_expires_at=now + timedelta(days=10),
        certificate_expires_at=now + timedelta(days=5),
    )
    await _create_tenant(
        db_session,
        owner_id=owner_id,
        slug="farfuture",
        domain_verified_at=now - timedelta(days=30),
        domain_expires_at=now + timedelta(days=120),
        certificate_expires_at=now + timedelta(days=200),
    )

    response = await client.get("/admin/operations/attention", headers=admin_headers)
    assert response.status_code == 200
    body = response.json()
    items = {item["key"]: item for item in body["items"]}
    assert items["domains.expiry"]["count"] == 1
    assert items["domains.expiry"]["severity"] == "high"
    assert items["domains.expiry"]["owner"] == "Growth"
    assert items["domains.expiry"]["days_until_expiry"] == 10
    assert "domain_status=expiring" in items["domains.expiry"]["href"]
    assert "domain_window=30" in items["domains.expiry"]["href"]
    assert "tab=customers" in items["domains.expiry"]["href"]
    assert items["domains.certificate_expiry"]["count"] == 1
    assert items["domains.certificate_expiry"]["severity"] == "critical"
    assert items["domains.certificate_expiry"]["days_until_expiry"] == 5
    assert "domain_certificate=expiring" in items["domains.certificate_expiry"]["href"]
    assert "domains.verification" not in items

    source = next(source for source in body["sources"] if source["key"] == "domains.custom")
    assert source["status"] == "ok"
    assert source["metadata_status"] == "complete"
    assert source["count"] == 2
    assert source["domain_expiring"] == 1
    assert source["certificate_expiring"] == 1
    assert source["unknown_domain_expiry"] == 0
    assert "example.com" not in response.text


async def test_attention_domain_unknown_and_unverified_metadata_is_partial(
    client: AsyncClient, db_session: AsyncSession, clean_domain_tenants
):
    admin_headers = await _headers(db_session, "admin")
    owner_id, _ = await _create_user(db_session)
    now = datetime.now(timezone.utc)
    await _create_tenant(
        db_session,
        owner_id=owner_id,
        slug="unknownmeta",
        domain_verified_at=now - timedelta(days=5),
        domain_expires_at=None,
        certificate_expires_at=None,
    )
    await _create_tenant(
        db_session,
        owner_id=owner_id,
        slug="unverified",
        domain_verified_at=None,
        domain_expires_at=now + timedelta(days=20),
        certificate_expires_at=now + timedelta(days=20),
    )

    response = await client.get("/admin/operations/attention", headers=admin_headers)
    assert response.status_code == 200
    body = response.json()
    source = next(source for source in body["sources"] if source["key"] == "domains.custom")
    assert source["status"] == "partial"
    assert source["metadata_status"] == "partial"
    assert source["unverified"] == 1
    assert source["unknown_domain_expiry"] == 1
    assert source["unknown_certificate_expiry"] == 1
    assert "unknown expiry metadata" in source["detail"]
    assert "unverified" in source["detail"]
    items = {item["key"]: item for item in body["items"]}
    assert items["domains.verification"]["count"] == 1
    assert "domain_status=unverified" in items["domains.verification"]["href"]
    assert items["domains.expiry"]["count"] == 1
    assert items["domains.expiry"]["metadata_status"] == "partial"
    assert body["partial"] is True


async def test_attention_all_unknown_domain_metadata_is_explicit(
    client: AsyncClient, db_session: AsyncSession, clean_domain_tenants
):
    admin_headers = await _headers(db_session, "admin")
    owner_id, _ = await _create_user(db_session)
    now = datetime.now(timezone.utc)
    await _create_tenant(
        db_session,
        owner_id=owner_id,
        slug="allunknown",
        domain_verified_at=now - timedelta(days=5),
        domain_expires_at=None,
        certificate_expires_at=None,
    )

    response = await client.get("/admin/operations/attention", headers=admin_headers)
    assert response.status_code == 200
    body = response.json()
    source = next(source for source in body["sources"] if source["key"] == "domains.custom")
    assert source["status"] == "partial"
    assert source["metadata_status"] == "unknown"
    assert "expiry metadata is not configured" in source["detail"]
    assert not any(item["key"] in {"domains.expiry", "domains.certificate_expiry"} for item in body["items"])


async def test_health_survives_one_failed_probe_and_hides_details(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    admin_headers = await _headers(db_session, "admin")
    monkeypatch.setattr(
        admin_operations_service,
        "_probe_database",
        AsyncMock(return_value=("healthy", None)),
    )
    monkeypatch.setattr(
        admin_operations_service,
        "_probe_redis",
        AsyncMock(return_value=("healthy", None)),
    )
    monkeypatch.setattr(
        admin_operations_service,
        "_probe_redis_cache",
        AsyncMock(return_value=("healthy", None)),
    )

    async def _failed_storage():
        raise RuntimeError("upstream-secret-sentinel")

    monkeypatch.setattr(admin_operations_service, "_probe_storage", _failed_storage)
    monkeypatch.setattr(
        admin_operations_service,
        "_probe_capacity",
        AsyncMock(return_value=("healthy", None, {"provider": "upstash", "configured": True})),
    )

    response = await client.get("/admin/operations/health", headers=admin_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] in {"degraded", "unhealthy"}
    assert body["sections"]["database"]["status"] == "healthy"
    assert body["sections"]["storage"]["status"] == "unhealthy"
    assert "upstream-secret-sentinel" not in response.text
    assert {"capacity", "billing", "job_queue", "compilations"} <= set(body["sections"])

    # The second request is served from the short-lived cache.
    cached = await client.get("/admin/operations/health", headers=admin_headers)
    assert cached.status_code == 200
    assert cached.json()["generated_at"] == body["generated_at"]


def _healthy_worker_payload(now: datetime | None = None) -> dict:
    current = now or datetime.now(timezone.utc)
    return {
        "status": "healthy",
        "observed_at": current.isoformat(),
        "last_check_at": current.isoformat(),
        "read_ok": True,
        "detail": None,
        "stale_after_seconds": worker_health_service.STALE_AFTER_SECONDS,
        "ttl_seconds": worker_health_service.HEARTBEAT_TTL_SECONDS,
        "active_workers": 0,
        "stale_workers": 0,
        "missing_metrics": 0,
        "components": [],
        "queue_ownership": {},
        "unowned_queues": [],
        "providers": [],
    }


def _zero_snapshot() -> dict:
    return {
        "total_24h": 0,
        "queued_24h": 0,
        "pending_24h": 0,
        "processing_24h": 0,
        "running_24h": 0,
        "completed_24h": 0,
        "failed_24h": 0,
        "stuck_compilations": 0,
        "stale_finalizations": 0,
        "oldest_active_at": None,
        "durations": [],
    }


def _patch_healthy_probes(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    probes = {
        "_probe_database": AsyncMock(return_value=("healthy", None)),
        "_probe_redis": AsyncMock(return_value=("healthy", None)),
        "_probe_redis_cache": AsyncMock(return_value=("healthy", None)),
        "_probe_storage": AsyncMock(return_value=("healthy", None)),
        "_probe_capacity": AsyncMock(
            return_value=("healthy", None, {"provider": "upstash", "configured": True})
        ),
    }
    for name, probe in probes.items():
        monkeypatch.setattr(admin_operations_service, name, probe)
    return probes


async def _healthy_billing(_db, now: datetime) -> dict:
    return {
        "failed_webhooks": 0,
        "failed_payments": 0,
        "past_due_subscriptions": 0,
        "observed_at": now.isoformat(),
    }


async def _healthy_jobs(_db, _now: datetime, *, snapshot=None) -> dict:
    return {
        "queued": 0,
        "processing": 0,
        "stuck": 0,
        "oldest_active_age_seconds": None,
    }


async def _healthy_compilations(_db, _now: datetime, *, snapshot=None) -> dict:
    return {
        "completed_24h": 0,
        "failed_24h": 0,
        "failure_rate": 0.0,
        "p95_seconds": None,
        "sample_size": 0,
    }


def _patch_healthy_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_operations_service, "_billing_metrics", _healthy_billing)
    monkeypatch.setattr(
        admin_operations_service,
        "_compilation_job_snapshot",
        AsyncMock(return_value=_zero_snapshot()),
    )
    monkeypatch.setattr(admin_operations_service, "_job_metrics", _healthy_jobs)
    monkeypatch.setattr(admin_operations_service, "_compilation_metrics", _healthy_compilations)
    monkeypatch.setattr(
        worker_health_service,
        "get_worker_health",
        AsyncMock(return_value=_healthy_worker_payload()),
    )


async def test_health_cache_miss_runs_bounded_selects(
    db_session: AsyncSession,
    test_engine,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        admin_operations_service, "_probe_redis", AsyncMock(return_value=("healthy", None))
    )
    monkeypatch.setattr(
        admin_operations_service, "_probe_redis_cache", AsyncMock(return_value=("healthy", None))
    )
    monkeypatch.setattr(
        admin_operations_service, "_probe_storage", AsyncMock(return_value=("healthy", None))
    )
    monkeypatch.setattr(
        admin_operations_service,
        "_probe_capacity",
        AsyncMock(return_value=("healthy", None, {"provider": "upstash", "configured": True})),
    )
    monkeypatch.setattr(
        worker_health_service,
        "get_worker_health",
        AsyncMock(return_value=_healthy_worker_payload()),
    )

    statements: list[str] = []

    def _before_cursor_execute(
        _conn, _cursor, statement, _parameters, _context, _executemany
    ) -> None:
        statements.append(statement)

    engine = test_engine.sync_engine
    event.listen(engine, "before_cursor_execute", _before_cursor_execute)
    try:
        body = await admin_operations_service.get_health(db_session)
    finally:
        event.remove(engine, "before_cursor_execute", _before_cursor_execute)

    selects = [statement for statement in statements if statement.lstrip().upper().startswith("SELECT")]
    assert len(selects) <= 4, selects
    assert {"billing", "job_queue", "compilations", "workers"} <= set(body["sections"])


async def test_health_cache_hit_skips_probes_and_keeps_generated_at(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    probes = _patch_healthy_probes(monkeypatch)
    billing = AsyncMock(
        return_value={
            "failed_webhooks": 0,
            "failed_payments": 0,
            "past_due_subscriptions": 0,
            "observed_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    snapshot = AsyncMock(return_value=_zero_snapshot())
    jobs = AsyncMock(return_value=await _healthy_jobs(None, datetime.now(timezone.utc)))
    compilations = AsyncMock(
        return_value=await _healthy_compilations(None, datetime.now(timezone.utc))
    )
    worker = AsyncMock(return_value=_healthy_worker_payload())
    monkeypatch.setattr(admin_operations_service, "_billing_metrics", billing)
    monkeypatch.setattr(admin_operations_service, "_compilation_job_snapshot", snapshot)
    monkeypatch.setattr(admin_operations_service, "_job_metrics", jobs)
    monkeypatch.setattr(admin_operations_service, "_compilation_metrics", compilations)
    monkeypatch.setattr(worker_health_service, "get_worker_health", worker)

    all_mocks = [*probes.values(), billing, snapshot, jobs, compilations, worker]
    first = await admin_operations_service.get_health(db_session)
    assert [mock.await_count for mock in all_mocks] == [1] * len(all_mocks)

    second = await admin_operations_service.get_health(db_session)
    assert second == first
    assert second["generated_at"] == first["generated_at"]
    assert [mock.await_count for mock in all_mocks] == [1] * len(all_mocks)


async def test_health_concurrent_expired_miss_refills_once(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    _patch_healthy_probes(monkeypatch)
    monkeypatch.setattr(
        admin_operations_service,
        "_compilation_job_snapshot",
        AsyncMock(return_value=_zero_snapshot()),
    )
    jobs = AsyncMock(return_value=await _healthy_jobs(None, datetime.now(timezone.utc)))
    compilations = AsyncMock(
        return_value=await _healthy_compilations(None, datetime.now(timezone.utc))
    )
    worker = AsyncMock(return_value=_healthy_worker_payload())
    monkeypatch.setattr(admin_operations_service, "_job_metrics", jobs)
    monkeypatch.setattr(admin_operations_service, "_compilation_metrics", compilations)
    monkeypatch.setattr(worker_health_service, "get_worker_health", worker)

    started = asyncio.Event()
    release = asyncio.Event()
    compute_calls = 0

    async def _blocking_billing(_db, now: datetime) -> dict:
        nonlocal compute_calls
        compute_calls += 1
        started.set()
        await release.wait()
        return await _healthy_billing(_db, now)

    monkeypatch.setattr(admin_operations_service, "_billing_metrics", _blocking_billing)
    admin_operations_service._health_cache = (time.monotonic() - 1, {"generated_at": "stale"})

    first_task = asyncio.create_task(admin_operations_service.get_health(db_session))
    await started.wait()
    second_task = asyncio.create_task(admin_operations_service.get_health(db_session))
    await asyncio.sleep(0.05)
    assert compute_calls == 1
    assert not second_task.done()
    release.set()
    first, second = await asyncio.gather(first_task, second_task)

    assert compute_calls == 1
    assert jobs.await_count == 1
    assert compilations.await_count == 1
    assert worker.await_count == 1
    assert first["generated_at"] != "stale"
    assert second["generated_at"] == first["generated_at"]


@pytest.mark.parametrize(
    ("section", "expected_key", "expected_detail", "target"),
    [
        ("billing", "billing", "Billing counters could not be checked", "_billing_metrics"),
        ("jobs", "job_queue", "Job queue metrics could not be checked", "_job_metrics"),
        ("compilations", "compilations", "Compile metrics could not be checked", "_compilation_metrics"),
    ],
)
async def test_health_isolates_metric_section_failure(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    section: str,
    expected_key: str,
    expected_detail: str,
    target: str,
):
    _patch_healthy_probes(monkeypatch)
    _patch_healthy_metrics(monkeypatch)

    async def _fail(*_args, **_kwargs):
        raise RuntimeError("section-secret")

    monkeypatch.setattr(admin_operations_service, target, _fail)

    body = await admin_operations_service.get_health(db_session)
    failed = body["sections"][expected_key]
    assert failed["status"] == "unhealthy"
    assert failed["detail"] == expected_detail
    assert failed["observed_at"] == body["generated_at"]
    assert "section-secret" not in repr(body)

    if section != "billing":
        assert body["sections"]["billing"]["status"] == "healthy"
    if section != "jobs":
        assert body["sections"]["job_queue"]["status"] == "healthy"
    if section != "compilations":
        assert body["sections"]["compilations"]["status"] == "healthy"
    assert body["sections"]["workers"]["status"] == "healthy"


async def test_health_worker_failure_preserves_unavailable_shape(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    _patch_healthy_probes(monkeypatch)
    _patch_healthy_metrics(monkeypatch)

    async def _fail(*_args, **_kwargs):
        raise RuntimeError("worker-secret")

    monkeypatch.setattr(worker_health_service, "get_worker_health", _fail)

    body = await admin_operations_service.get_health(db_session)
    workers = body["workers"]
    expected = worker_health_service.unavailable_worker_health(
        now=datetime.fromisoformat(body["generated_at"])
    )
    assert set(workers) == set(expected)
    assert workers["status"] == "unhealthy"
    assert workers["read_ok"] is False
    assert workers["detail"] == "Worker heartbeats could not be read"
    assert workers["observed_at"] == body["generated_at"]
    assert body["sections"]["workers"]["status"] == "unhealthy"
    assert body["sections"]["workers"]["observed_at"] == body["generated_at"]
    assert "worker-secret" not in repr(body)


async def test_health_snapshot_failure_falls_back_per_section(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    _patch_healthy_probes(monkeypatch)
    monkeypatch.setattr(admin_operations_service, "_billing_metrics", _healthy_billing)
    monkeypatch.setattr(
        worker_health_service,
        "get_worker_health",
        AsyncMock(return_value=_healthy_worker_payload()),
    )

    async def _snapshot_fail(*_args, **_kwargs):
        raise RuntimeError("snapshot-secret")

    monkeypatch.setattr(admin_operations_service, "_compilation_job_snapshot", _snapshot_fail)

    body = await admin_operations_service.get_health(db_session)
    assert body["sections"]["job_queue"].get("detail") is None
    assert body["sections"]["compilations"].get("detail") is None
    assert "snapshot-secret" not in repr(body)


async def test_health_worker_reads_start_concurrently_with_db_metrics(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    _patch_healthy_probes(monkeypatch)
    _patch_healthy_metrics(monkeypatch)
    worker_started = asyncio.Event()
    db_started = asyncio.Event()

    async def _blocking_worker(*_args, **_kwargs) -> dict:
        worker_started.set()
        await db_started.wait()
        return _healthy_worker_payload()

    async def _blocking_billing(_db, now: datetime) -> dict:
        db_started.set()
        await asyncio.wait_for(worker_started.wait(), timeout=1)
        return await _healthy_billing(_db, now)

    monkeypatch.setattr(worker_health_service, "get_worker_health", _blocking_worker)
    monkeypatch.setattr(admin_operations_service, "_billing_metrics", _blocking_billing)
    body = await admin_operations_service.get_health(db_session)
    assert body["sections"]["workers"]["status"] == "healthy"


async def test_health_metrics_preserve_counts_stuck_and_p95(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    now = datetime.now(timezone.utc)
    baseline_jobs = await admin_operations_service._job_metrics(db_session, now)
    baseline_compilations = await admin_operations_service._compilation_metrics(db_session, now)
    baseline_billing = await admin_operations_service._billing_metrics(db_session, now)

    user_id = str(uuid.uuid4())
    compilation_ids = [str(uuid.uuid4()) for _ in range(8)]
    finalization_id = str(uuid.uuid4())
    finalization_job_id = f"job_{uuid.uuid4().hex}"
    webhook_id = str(uuid.uuid4())
    payment_id = str(uuid.uuid4())

    await db_session.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, 'Ops Metrics', 'user', true, 'free', 'active', false)"
        ),
        {"id": user_id, "email": f"test_ops_metrics_{user_id.replace('-', '')}@example.com"},
    )

    compilation_rows = [
        ("queued", now - timedelta(hours=1), None),
        ("pending", now - timedelta(hours=2), None),
        ("processing", now - timedelta(minutes=5), None),
        ("running", now - timedelta(hours=3), None),
        ("processing", now - timedelta(minutes=40), None),
        ("completed", now - timedelta(minutes=20), 10.0),
        ("completed", now - timedelta(minutes=10), 40.0),
        ("failed", now - timedelta(minutes=30), 1.0),
    ]
    for compilation_id, (status, created_at, duration) in zip(compilation_ids, compilation_rows):
        await db_session.execute(
            text(
                "INSERT INTO compilations (id, job_id, status, created_at, compilation_time) "
                "VALUES (:id, :job_id, :status, :created, :duration)"
            ),
            {
                "id": compilation_id,
                "job_id": f"job_{uuid.uuid4().hex}",
                "status": status,
                "created": created_at,
                "duration": duration,
            },
        )
    await db_session.execute(
        text(
            "INSERT INTO job_finalizations (id, job_id, state, created_at, expires_at) "
            "VALUES (:id, :job_id, 'pending', :created, :expires)"
        ),
        {
            "id": finalization_id,
            "job_id": finalization_job_id,
            "created": now - timedelta(minutes=45),
            "expires": now + timedelta(hours=1),
        },
    )
    await db_session.execute(
        text(
            "INSERT INTO billing_webhook_events "
            "(id, provider, event_id, event_type, payload_sha256, status, attempts, received_at) "
            "VALUES (:id, 'dodo', :event_id, 'payment.failed', :sha, 'failed', 1, :received)"
        ),
        {
            "id": webhook_id,
            "event_id": f"evt_{uuid.uuid4().hex}",
            "sha": "b" * 64,
            "received": now - timedelta(minutes=5),
        },
    )
    await db_session.execute(
        text(
            "INSERT INTO payments (id, user_id, provider, provider_payment_id, "
            "amount, currency, status, created_at) "
            "VALUES (:id, :uid, 'dodo', :provider_payment, 100, 'INR', 'failed', :created)"
        ),
        {
            "id": payment_id,
            "uid": user_id,
            "provider_payment": f"pay_{uuid.uuid4().hex}",
            "created": now - timedelta(minutes=5),
        },
    )
    await db_session.commit()

    try:
        jobs = await admin_operations_service._job_metrics(db_session, now)
        compilations = await admin_operations_service._compilation_metrics(db_session, now)
        billing = await admin_operations_service._billing_metrics(db_session, now)

        assert jobs["queued"] - baseline_jobs["queued"] == 2
        assert jobs["processing"] - baseline_jobs["processing"] == 3
        assert jobs["stuck"] - baseline_jobs["stuck"] == 5
        assert compilations["completed_24h"] - baseline_compilations["completed_24h"] == 2
        assert compilations["failed_24h"] - baseline_compilations["failed_24h"] == 1
        assert compilations["sample_size"] - baseline_compilations["sample_size"] == 8
        synthetic = _zero_snapshot()
        synthetic.update(
            {
                "completed_24h": 2,
                "failed_24h": 1,
                "total_24h": 3,
                "durations": [10.0, 40.0],
            }
        )
        synthetic_metrics = await admin_operations_service._compilation_metrics(
            db_session, now, snapshot=synthetic
        )
        assert synthetic_metrics["p95_seconds"] == 40.0
        assert synthetic_metrics["failure_rate"] == 33.3
        assert billing["failed_webhooks"] - baseline_billing["failed_webhooks"] == 1
        assert billing["failed_payments"] - baseline_billing["failed_payments"] == 1
    finally:
        await db_session.execute(
            text("DELETE FROM job_finalizations WHERE id = :id"), {"id": finalization_id}
        )
        await db_session.execute(
            text("DELETE FROM compilations WHERE id = ANY(:ids)"), {"ids": compilation_ids}
        )
        await db_session.execute(
            text("DELETE FROM billing_webhook_events WHERE id = :id"), {"id": webhook_id}
        )
        await db_session.execute(text("DELETE FROM payments WHERE id = :id"), {"id": payment_id})
        await db_session.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
        await db_session.commit()
