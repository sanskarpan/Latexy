"""Activation funnel contract (#2308, #2318 AS-06).

The PostHog activation funnel must use the same milestone names as the
first-party admin activation report, and funnel capture must emit each
milestone in order without requiring a PostHog personal key or network call.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.core.config import settings
from app.services.admin_growth_service import ACTIVATION_STEPS
from app.services.posthog_service import MIRRORED_EVENT_TYPES, posthog_service

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACT_PATH = REPO_ROOT / "frontend" / "src" / "lib" / "analytics" / "activation-funnel.json"


def _contract() -> dict:
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def test_funnel_contract_uses_first_party_activation_milestones():
    contract = _contract()
    contract_keys = [milestone["key"] for milestone in contract["milestones"]]
    first_party_keys = [key for key, _label in ACTIVATION_STEPS]
    assert contract_keys == first_party_keys


class _FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def capture(self, event, **kwargs):
        self.calls.append((event, kwargs))


def test_synthetic_signup_traverses_every_funnel_step(monkeypatch):
    monkeypatch.setattr(settings, "POSTHOG_API_KEY", "phc_test")
    monkeypatch.setattr(settings, "POSTHOG_ENABLED", True)
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    fake = _FakeClient()
    monkeypatch.setattr(posthog_service, "_client", fake)
    monkeypatch.setattr(posthog_service, "_attempted", True)

    for milestone in _contract()["milestones"]:
        event = milestone["event"]
        if event.startswith("backend_"):
            base = event.removeprefix("backend_")
            if base in MIRRORED_EVENT_TYPES:
                posthog_service.capture_event(
                    user_id="synthetic-user", event_type=base, metadata={"surface": "test"}
                )
                continue
        posthog_service.capture("synthetic-user", event, {"surface": "test"})

    emitted = [event for event, _kwargs in fake.calls]
    assert emitted == [milestone["event"] for milestone in _contract()["milestones"]]
