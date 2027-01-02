"""Guard: every risk-class setting is documented in .env.example (#980).

The risk class is a config default that is **empty** or points at **localhost** —
exactly the defaults that are silently wrong in a deployed environment (a boot
assert fires, or a service quietly talks to a Redis/Minio/URL that isn't there).
Genuinely-safe defaults (timeouts, pool sizes, feature flags) are not the concern.

This test reads the live ``Settings`` model fields and asserts each risk-class
setting is present in ``.env.example``, so the deployed Modal secret has a source
of truth and new empty/localhost settings can't be added without documenting them.
"""

from __future__ import annotations

from pathlib import Path

from app.core.config import Settings

_BACKEND = Path(__file__).resolve().parent.parent
_ENV_EXAMPLE = _BACKEND / ".env.example"


def _is_risk_default(default: object) -> bool:
    return isinstance(default, str) and (
        default == "" or "localhost" in default or "127.0.0.1" in default
    )


def _risk_settings() -> dict[str, str]:
    risk: dict[str, str] = {}
    for name, field in Settings.model_fields.items():
        default = field.default
        if _is_risk_default(default):
            risk[name] = default
    return risk


def _documented_keys() -> set[str]:
    keys: set[str] = set()
    for line in _ENV_EXAMPLE.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            keys.add(line.split("=", 1)[0].strip())
    return keys


def test_risk_class_settings_are_documented_in_env_example():
    risk = _risk_settings()
    documented = _documented_keys()
    missing = sorted(k for k in risk if k not in documented)
    assert not missing, (
        "These settings default to empty-or-localhost but are undocumented in "
        f".env.example (see #980): {missing}"
    )


def test_risk_class_discovery_is_not_vacuous():
    # Guard against a silent model change that would make the documentation
    # check above pass without checking the settings that actually matter.
    risk = _risk_settings()
    assert "REDIS_CACHE_URL" in risk
    assert "DATABASE_URL" in risk
