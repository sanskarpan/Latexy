"""Activation funnel writer contract (#2308, #2318 AS-06).

The PostHog activation funnel must use the same milestone names as the
first-party admin activation report, and every funnel event must have a live
writer in the backend. A static scan keeps this honest in CI without requiring
a PostHog personal key or a network call.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from app.core.config import settings
from app.services.admin_growth_service import ACTIVATION_STEPS
from app.services.posthog_service import MIRRORED_EVENT_TYPES, posthog_service

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_APP = REPO_ROOT / "backend" / "app"
CONTRACT_PATH = REPO_ROOT / "frontend" / "src" / "lib" / "analytics" / "activation-funnel.json"
# The allowlist definition itself contains every event name. Exclude it so the
# scan cannot pass merely by reading the vocabulary it is validating.
EXCLUDED_WRITER_FILES = {BACKEND_APP / "services" / "posthog_service.py"}


def _contract() -> dict:
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def _backend_source() -> str:
    chunks: list[str] = []
    for path in BACKEND_APP.rglob("*.py"):
        if path in EXCLUDED_WRITER_FILES:
            continue
        chunks.append(path.read_text(encoding="utf-8"))
    return "\n".join(chunks)


def _has_explicit_event_literal(source: str, event: str) -> bool:
    return bool(re.search(rf'(?<![\w.])["\']{re.escape(event)}["\']', source))


def _has_mirrored_writer(source: str, base_event: str) -> bool:
    """A mirror name is live when its base event has a writer call site."""
    patterns = (
        rf'event_type\s*=\s*["\']{re.escape(base_event)}["\']',
        rf'add_task\([^)]*["\']{re.escape(base_event)}["\']',
    )
    if any(re.search(pattern, source, re.DOTALL) for pattern in patterns):
        return True
    # Career actions and other named constants are declared as the literal
    # action name and forwarded through ``capture_event``.
    return _has_explicit_event_literal(source, base_event)


def test_funnel_contract_uses_first_party_activation_milestones():
    contract = _contract()
    contract_keys = [milestone["key"] for milestone in contract["milestones"]]
    first_party_keys = [key for key, _label in ACTIVATION_STEPS]
    assert contract_keys == first_party_keys


def test_every_funnel_event_has_a_live_writer():
    source = _backend_source()
    for milestone in _contract()["milestones"]:
        event = milestone["event"]
        if event.startswith("backend_"):
            base = event.removeprefix("backend_")
            if base in MIRRORED_EVENT_TYPES:
                assert _has_mirrored_writer(source, base), (
                    f"No writer found for mirrored activation event {event!r} "
                    f"(base {base!r})"
                )
                continue
        assert _has_explicit_event_literal(source, event), (
            f"No writer found for explicit activation event {event!r}"
        )


def test_every_allowlisted_mirror_event_has_a_live_writer():
    source = _backend_source()
    for event in sorted(MIRRORED_EVENT_TYPES):
        assert _has_mirrored_writer(source, event), (
            f"Allowlisted mirror event {event!r} has no live writer. Add one or "
            "remove it from MIRRORED_EVENT_TYPES."
        )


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
