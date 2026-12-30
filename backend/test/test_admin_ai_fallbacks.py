"""Admin AI fallback and prompt-version analytics (#2094/#2096)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.services import admin_alert_service
from app.services.admin_ai_fallbacks_service import ai_fallback_alert_signal
from app.services.admin_ai_prompt_versions_service import _safe_csv_cell

_UNSET = object()


@pytest.fixture(autouse=True)
async def _isolate_telemetry(db_session: AsyncSession):
    await db_session.execute(text("DELETE FROM llm_call_attempts"))
    await db_session.execute(text("DELETE FROM admin_alerts WHERE dedupe_key = 'ai.fallback_rate'"))
    await db_session.commit()
    yield
    await db_session.execute(text("DELETE FROM llm_call_attempts"))
    await db_session.execute(text("DELETE FROM admin_alerts WHERE dedupe_key = 'ai.fallback_rate'"))
    await db_session.commit()


async def _create_user(db: AsyncSession, *, role: str = "user", plan: str = "pro") -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, 'AI Telemetry User', :role, true, :plan, 'active', false)"
        ),
        {
            "id": user_id,
            "email": f"test_ai_telemetry_{user_id.replace('-', '')}@example.com",
            "role": role,
            "plan": plan,
        },
    )
    await db.commit()
    return user_id


async def _headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"test_sess_ai_telemetry_{uuid.uuid4().hex}"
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


async def _admin_headers(db: AsyncSession) -> dict[str, str]:
    return await _headers(db, await _create_user(db, role="admin"))


def _row(
    *,
    occurred_at: datetime | None = None,
    provider: str = "openai",
    model: str = "gpt-4o-mini",
    feature: str = "resume_optimization",
    plan: str = "pro",
    status: str = "success",
    retry_reason: str = "none",
    error_class: str | None = None,
    latency_ms: float | None = 120.0,
    requested_provider: object = _UNSET,
    requested_model: object = _UNSET,
    fallback_reason: str = "none",
    prompt_id: str = "resume.optimization",
    prompt_version: str = "v1",
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cost_usd: float | None = None,
    run_ref: str | None = None,
) -> dict:
    return {
        "occurred_at": occurred_at or datetime.now(timezone.utc) - timedelta(minutes=1),
        "provider": provider,
        "model": model,
        "feature": feature,
        "plan": plan,
        "run_ref": run_ref or f"run_{uuid.uuid4().hex[:20]}",
        "attempt_number": 1,
        "status": status,
        "retry_reason": retry_reason,
        "error_class": error_class,
        "latency_ms": latency_ms,
        "requested_provider": (
            "openai" if requested_provider is _UNSET else requested_provider
        ),
        "requested_model": model if requested_model is _UNSET else requested_model,
        "fallback_reason": fallback_reason,
        "prompt_id": prompt_id,
        "prompt_version": prompt_version,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": cost_usd,
    }


async def _seed(db: AsyncSession, rows: list[dict]) -> None:
    if not rows:
        return
    await db.execute(
        text(
            "INSERT INTO llm_call_attempts "
            "(occurred_at, provider, model, feature, plan, run_ref, attempt_number, "
            "status, retry_reason, error_class, latency_ms, requested_provider, "
            "requested_model, fallback_reason, prompt_id, prompt_version, "
            "input_tokens, output_tokens, cost_usd) "
            "VALUES (:occurred_at, :provider, :model, :feature, :plan, :run_ref, "
            ":attempt_number, :status, :retry_reason, :error_class, :latency_ms, "
            ":requested_provider, :requested_model, :fallback_reason, :prompt_id, "
            ":prompt_version, :input_tokens, :output_tokens, :cost_usd)"
        ),
        rows,
    )
    await db.commit()


class TestAdminAiFallbacksEndpoint:
    async def test_auth_filters_rates_sparse_reasons_and_reconciliation(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user_headers = await _headers(db_session, await _create_user(db_session))
        forbidden = await client.get("/admin/analytics/ai-fallbacks?days=30", headers=user_headers)
        assert forbidden.status_code == 403
        anonymous = await client.get("/admin/analytics/ai-fallbacks?days=30")
        assert anonymous.status_code == 401

        admin_headers = await _admin_headers(db_session)
        rows: list[dict] = []
        for _ in range(5):
            rows.append(
                _row(
                    status="success",
                    latency_ms=100.0,
                    input_tokens=10,
                    output_tokens=5,
                    cost_usd=0.001,
                )
            )
        rows.extend(
            [
                _row(
                    provider="anthropic",
                    model="claude",
                    requested_provider="openai",
                    requested_model="gpt-4o-mini",
                    fallback_reason="rate_limit",
                    status="success",
                ),
                _row(
                    provider="anthropic",
                    model="claude",
                    requested_provider="openai",
                    requested_model="gpt-4o-mini",
                    fallback_reason="timeout",
                    status="timeout",
                    retry_reason="timeout",
                    error_class="timeout",
                ),
                _row(
                    provider="openai",
                    model="legacy-model",
                    requested_provider=None,
                    requested_model=None,
                    fallback_reason="none",
                    status="success",
                    run_ref="secret-legacy-run-reference",
                ),
                _row(
                    provider="openai",
                    model="legacy-model",
                    requested_provider=None,
                    requested_model=None,
                    fallback_reason="none",
                    status="success",
                ),
                _row(
                    provider="gemini",
                    model="gemini-pro",
                    feature="cover_letter",
                    plan="free",
                    requested_provider="openai",
                    requested_model="gpt-4o-mini",
                    fallback_reason="model_override",
                    status="success",
                ),
            ]
        )
        await _seed(db_session, rows)

        response = await client.get("/admin/analytics/ai-fallbacks?days=30", headers=admin_headers)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["sparse_threshold"] == 5
        overall = body["overall"]
        assert overall["attempts"] == 10
        assert overall["attributed_attempts"] == 8
        assert overall["legacy_unattributed_attempts"] == 2
        assert overall["fallback_attempts"] == 3
        assert overall["attributed_fallback_attempts"] == 3
        assert overall["fallback_rate_pct"] == pytest.approx(37.5)
        assert overall["successes"] == 9
        assert overall["timeouts"] == 1
        assert "secret-legacy-run-reference" not in response.text

        by_provider = {row["value"]: row for row in body["by_provider"]}
        assert by_provider["openai"]["attempts"] == 7
        assert by_provider["anthropic"]["fallback_attempts"] == 2
        assert by_provider["gemini"]["sparse"] is True

        by_feature = {row["value"]: row for row in body["by_feature"]}
        assert by_feature["resume_optimization"]["attempts"] == 9
        assert by_feature["cover_letter"]["attempts"] == 1
        assert by_feature["cover_letter"]["sparse"] is True

        requested_models = {row["value"]: row for row in body["by_requested_model"]}
        assert requested_models["gpt-4o-mini"]["attempts"] == 8
        assert requested_models["unknown"]["attempts"] == 2

        routes = {row["value"]: row for row in body["by_route"]}
        assert routes["openai->openai"]["attempts"] == 5
        assert routes["openai->anthropic"]["fallback_attempts"] == 2
        assert routes["unknown->openai"]["attempts"] == 2
        assert routes["openai->gemini"]["route_kind"] == "provider_fallback"

        reasons = {row["reason"]: row for row in body["fallback_reasons"]}
        assert reasons["rate_limit"]["attempts"] == 1
        assert reasons["timeout"]["attempts"] == 1
        assert reasons["model_override"]["attempts"] == 1
        assert reasons["rate_limit"]["share_pct"] == pytest.approx(33.33)
        assert "none" not in reasons

        assert body["missing_dimensions"]["requested_model"] == 2
        assert body["missing_dimensions"]["requested_provider"] == 2
        assert body["missing_dimensions"]["legacy_unattributed"] == 2
        assert body["reconciliation"]["attributed_reconcile"] is True
        assert body["reconciliation"]["fallback_reasons_reconcile"] is True
        assert body["reconciliation"]["all_dimensions_reconcile"] is True
        assert body["reconciliation"]["total_attempts"] == 10
        assert body["suppression"]["user_dimension_included"] is False
        assert body["privacy"]["aggregate_only"] is True
        assert "prompts" in body["privacy"]["fields_excluded"]
        assert body["alert_metadata"]["kind"] == "ai.fallback_rate"
        assert body["alert_metadata"]["schedule_minutes"] == 5
        assert body["alert_metadata"]["auto_disable_providers"] is False

        filtered = await client.get(
            "/admin/analytics/ai-fallbacks"
            "?days=30&plan=free&feature=cover_letter&provider=gemini&model=gemini-pro",
            headers=admin_headers,
        )
        assert filtered.status_code == 200, filtered.text
        filtered_body = filtered.json()
        assert filtered_body["filters"] == {
            "plan": "free",
            "feature": "cover_letter",
            "provider": "gemini",
            "model": "gemini-pro",
        }
        assert filtered_body["overall"]["attempts"] == 1
        assert filtered_body["overall"]["fallback_rate_pct"] == pytest.approx(100.0)
        assert filtered_body["overall"]["sparse"] is True

    async def test_empty_window_and_days_bounds(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        empty = await client.get(
            "/admin/analytics/ai-fallbacks?days=30&provider=no-such-provider",
            headers=admin_headers,
        )
        assert empty.status_code == 200, empty.text
        body = empty.json()
        assert body["overall"]["attempts"] == 0
        assert body["overall"]["fallback_rate_pct"] == 0.0
        assert body["by_provider"] == []
        assert body["fallback_reasons"] == []
        assert body["reconciliation"]["all_dimensions_reconcile"] is True
        assert (
            await client.get("/admin/analytics/ai-fallbacks?days=0", headers=admin_headers)
        ).status_code == 422
        assert (
            await client.get("/admin/analytics/ai-fallbacks?days=366", headers=admin_headers)
        ).status_code == 422


class TestAdminAiPromptVersionsEndpoint:
    async def test_auth_rollups_ab_missing_unknown_pricing_and_filters(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user_headers = await _headers(db_session, await _create_user(db_session))
        forbidden = await client.get(
            "/admin/analytics/prompt-versions?days=30", headers=user_headers
        )
        assert forbidden.status_code == 403
        assert (
            await client.get("/admin/analytics/prompt-versions?days=30")
        ).status_code == 401

        admin_headers = await _admin_headers(db_session)
        rows: list[dict] = []
        for latency, status, cost in (
            (100.0, "success", 0.001),
            (200.0, "success", 0.001),
            (300.0, "success", 0.001),
        ):
            rows.append(
                _row(
                    latency_ms=latency,
                    status=status,
                    input_tokens=10,
                    output_tokens=5,
                    cost_usd=cost,
                )
            )
        rows.append(
            _row(
                latency_ms=400.0,
                status="timeout",
                retry_reason="timeout",
                error_class="timeout",
                input_tokens=10,
                output_tokens=0,
                cost_usd=None,
            )
        )
        rows.append(
            _row(
                latency_ms=500.0,
                status="error",
                retry_reason="none",
                error_class="provider_error",
                input_tokens=10,
                output_tokens=0,
                cost_usd=None,
            )
        )
        for latency in (50.0, 150.0):
            rows.append(
                _row(
                    prompt_version="v2",
                    model="unknown-model",
                    latency_ms=latency,
                    status="success",
                    input_tokens=10,
                    output_tokens=5,
                    cost_usd=None,
                )
            )
        rows.append(
            _row(
                prompt_id="unknown",
                prompt_version="unknown",
                model="gpt-4o-mini",
                latency_ms=10.0,
                status="success",
                input_tokens=None,
                output_tokens=None,
                cost_usd=None,
            )
        )
        await _seed(db_session, rows)

        response = await client.get(
            "/admin/analytics/prompt-versions?days=30", headers=admin_headers
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["sparse_threshold"] == 5
        assert body["overall"]["attempts"] == 8
        rollups = {(row["prompt_id"], row["prompt_version"]): row for row in body["by_version"]}
        v1 = rollups[("resume.optimization", "v1")]
        assert v1["attempts"] == v1["volume"] == 5
        assert v1["successes"] == 3
        assert v1["errors"] == 1
        assert v1["timeouts"] == 1
        assert v1["success_rate_pct"] == pytest.approx(60.0)
        assert v1["error_rate_pct"] == pytest.approx(20.0)
        assert v1["timeout_rate_pct"] == pytest.approx(20.0)
        assert v1["p50_ms"] == pytest.approx(300.0)
        assert v1["p95_ms"] == pytest.approx(480.0)
        assert v1["mean_ms"] == pytest.approx(300.0)
        assert v1["input_tokens"] == 50
        assert v1["output_tokens"] == 15
        assert v1["tokens"] == 65
        assert v1["recorded_cost_usd"] == pytest.approx(0.003)
        assert v1["recorded_cost_attempts"] == 3
        assert v1["estimated_cost_attempts"] == 2
        assert v1["unknown_pricing_attempts"] == 0
        assert v1["unknown_pricing"] is False
        assert v1["estimated"] is True
        assert v1["cost_usd"] == pytest.approx(0.003003)
        assert v1["sparse"] is False

        v2 = rollups[("resume.optimization", "v2")]
        assert v2["attempts"] == 2
        assert v2["success_rate_pct"] == pytest.approx(100.0)
        assert v2["p50_ms"] == pytest.approx(100.0)
        assert v2["p95_ms"] == pytest.approx(145.0)
        assert v2["mean_ms"] == pytest.approx(100.0)
        assert v2["unknown_pricing"] is True
        assert v2["unknown_pricing_attempts"] == 2
        assert v2["estimated"] is True
        assert v2["cost_usd"] == pytest.approx(0.00009)
        assert v2["sparse"] is True

        unknown = rollups[("unknown", "unknown")]
        assert unknown["attempts"] == 1
        # No token data (e.g. an early timeout) must not invent a pricing gap
        # for a priced model, even in the missing-prompt-metadata bucket.
        assert unknown["unknown_pricing"] is False
        assert unknown["unknown_pricing_attempts"] == 0
        assert unknown["estimated_cost_attempts"] == 0
        assert unknown["pricing_status"] == "no_cost_data"
        assert body["overall"]["unknown_pricing_attempts"] == 2
        assert body["missing_versions"]["total"] == 1
        assert body["missing_versions"]["prompt_id"] == 1
        assert body["missing_versions"]["prompt_version"] == 1
        assert body["missing_versions"]["unknown_bucket_attempts"] == 1
        assert body["reconciliation"]["versions_reconcile"] is True
        assert body["reconciliation"]["total_attempts"] == 8
        assert body["reconciliation"]["latency_samples"] == 8
        assert body["privacy"]["aggregate_only"] is True
        assert body["privacy"]["prompt_text_stored"] is False

        ab = await client.get(
            "/admin/analytics/prompt-versions"
            "?days=30&version_a=v1&version_b=v2&prompt_id=resume.optimization",
            headers=admin_headers,
        )
        assert ab.status_code == 200, ab.text
        comparison = ab.json()["ab_comparison"]
        assert comparison["comparable"] is True
        assert comparison["a"]["attempts"] == 5
        assert comparison["b"]["attempts"] == 2
        assert comparison["deltas"]["attempts"] == -3.0
        assert comparison["deltas"]["success_rate_pct"] == pytest.approx(40.0)
        assert comparison["deltas"]["p50_ms"] == pytest.approx(-200.0)
        assert comparison["deltas"]["p95_ms"] == pytest.approx(-335.0)
        assert comparison["deltas"]["cost_usd"] == pytest.approx(0.00009 - 0.003003)

        filtered = await client.get(
            "/admin/analytics/prompt-versions"
            "?days=30&prompt_id=resume.optimization&version=v2&provider=openai&model=unknown-model",
            headers=admin_headers,
        )
        assert filtered.status_code == 200, filtered.text
        filtered_body = filtered.json()
        assert filtered_body["overall"]["attempts"] == 2
        assert len(filtered_body["by_version"]) == 1
        assert filtered_body["by_version"][0]["prompt_version"] == "v2"
        assert (
            await client.get(
                "/admin/analytics/prompt-versions?days=30&version_a=v1", headers=admin_headers
            )
        ).status_code == 422
        # A/B comparison requires prompt_id so versions from different prompts
        # can never be mixed together.
        mixed_prompt_ab = await client.get(
            "/admin/analytics/prompt-versions?days=30&version_a=v1&version_b=v2",
            headers=admin_headers,
        )
        assert mixed_prompt_ab.status_code == 422
        assert "prompt_id" in mixed_prompt_ab.json()["detail"]

    async def test_csv_export_is_formula_safe(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        await _seed(db_session, [_row(latency_ms=100.0)])
        response = await client.get(
            "/admin/analytics/prompt-versions?days=30&format=csv", headers=admin_headers
        )
        assert response.status_code == 200, response.text
        assert "text/csv" in response.headers["content-type"]
        assert "prompt_id,prompt_version,attempts" in response.text
        assert "resume.optimization,v1" in response.text
        assert _safe_csv_cell("=HYPERLINK(\"http://evil\")").startswith("'=")
        assert _safe_csv_cell("+1") == "'+1"
        assert _safe_csv_cell("-1") == "'-1"
        assert _safe_csv_cell("@sum") == "'@sum"


class TestAiFallbackAlertSignal:
    async def test_threshold_minimum_and_window(self, monkeypatch, db_session: AsyncSession):
        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        monkeypatch.setattr(settings, "AI_FALLBACK_ALERT_THRESHOLD_PCT", 25.0)
        monkeypatch.setattr(settings, "AI_FALLBACK_ALERT_MIN_ATTEMPTS", 5)
        monkeypatch.setattr(settings, "AI_FALLBACK_ALERT_WINDOW_HOURS", 24)

        async def clear():
            await db_session.execute(text("DELETE FROM llm_call_attempts"))
            await db_session.commit()

        # Too few attributed samples: no signal even with 100% fallbacks.
        await _seed(
            db_session,
            [
                _row(
                    occurred_at=now - timedelta(minutes=5),
                    provider="anthropic",
                    model="claude",
                    requested_provider="openai",
                    fallback_reason="rate_limit",
                )
                for _ in range(4)
            ],
        )
        assert await ai_fallback_alert_signal(db_session, now) is None

        # Minimum met but rate below threshold: no signal.
        await clear()
        await _seed(
            db_session,
            [
                _row(
                    occurred_at=now - timedelta(minutes=5),
                    provider="anthropic",
                    model="claude",
                    requested_provider="openai",
                    fallback_reason="rate_limit",
                ),
                *[
                    _row(occurred_at=now - timedelta(minutes=2), provider="openai")
                    for _ in range(4)
                ],
            ],
        )
        assert await ai_fallback_alert_signal(db_session, now) is None

        # Rate reaches threshold; legacy rows and rows outside the window do not
        # dilute the attributed denominator.
        await clear()
        await _seed(
            db_session,
            [
                *[
                    _row(
                        occurred_at=now - timedelta(minutes=1),
                        provider="anthropic" if index < 2 else "openai",
                        model="claude" if index < 2 else "gpt-4o-mini",
                        requested_provider="openai",
                        requested_model="gpt-4o-mini",
                        fallback_reason="timeout" if index < 2 else "none",
                    )
                    for index in range(7)
                ],
                _row(
                    occurred_at=now - timedelta(hours=30),
                    provider="anthropic",
                    model="claude",
                    requested_provider="openai",
                    fallback_reason="rate_limit",
                ),
                _row(
                    occurred_at=now - timedelta(minutes=1),
                    provider="openai",
                    model="legacy",
                    requested_provider=None,
                    requested_model=None,
                ),
            ],
        )
        signal = await ai_fallback_alert_signal(db_session, now)
        assert signal is not None
        assert signal["kind"] == "ai.fallback_rate"
        assert signal["dedupe_key"] == "ai.fallback_rate"
        assert signal["owner"] == "Platform"
        payload = signal["payload"]
        assert payload["attributed_attempts"] == 7
        assert payload["fallback_attempts"] == 2
        assert payload["fallback_rate_pct"] == pytest.approx(28.57)
        assert payload["threshold_pct"] == 25.0
        assert payload["min_attempts"] == 5
        assert payload["window_hours"] == 24
        assert payload["legacy_unattributed_attempts"] == 1
        assert payload["auto_disable_providers"] is False
        assert set(payload) == {
            "window_hours",
            "window_start",
            "window_end",
            "fallback_rate_pct",
            "threshold_pct",
            "attributed_attempts",
            "fallback_attempts",
            "legacy_unattributed_attempts",
            "min_attempts",
            "auto_disable_providers",
        }
        serialized = str(signal).lower()
        assert "secret" not in serialized
        assert "prompt" not in serialized
        assert "user" not in serialized

    async def test_rule_is_wired_into_existing_signal_collection(
        self, monkeypatch, db_session: AsyncSession
    ):
        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        monkeypatch.setattr(settings, "AI_FALLBACK_ALERT_THRESHOLD_PCT", 10.0)
        monkeypatch.setattr(settings, "AI_FALLBACK_ALERT_MIN_ATTEMPTS", 2)
        monkeypatch.setattr(settings, "AI_FALLBACK_ALERT_WINDOW_HOURS", 1)
        await _seed(
            db_session,
            [
                _row(
                    occurred_at=now - timedelta(minutes=1),
                    provider="anthropic",
                    model="claude",
                    requested_provider="openai",
                    fallback_reason="provider_error",
                    error_class="provider_error",
                ),
                _row(occurred_at=now - timedelta(minutes=1), provider="openai"),
            ],
        )
        signals = await admin_alert_service.collect_signals(db_session, now)
        matching = [signal for signal in signals if signal["dedupe_key"] == "ai.fallback_rate"]
        assert len(matching) == 1
        assert matching[0]["payload"]["fallback_rate_pct"] == pytest.approx(50.0)
