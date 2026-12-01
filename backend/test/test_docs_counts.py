"""Docs counts must match the generated catalog (DOC-01, #2323)."""

from __future__ import annotations

from pathlib import Path

from app.core.feature_registry import FEATURE_REGISTRY, gateable_keys

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "app" / "data" / "templates"


def _read(relative: str) -> str:
    return (_REPO_ROOT / relative).read_text(encoding="utf-8")


def test_launch_checklist_registry_counts_match_code():
    text = _read("docs/LAUNCH_CHECKLIST.md")
    assert f"{len(FEATURE_REGISTRY)} registry entries" in text
    assert f"{len(gateable_keys())} switches" in text
    assert "160 registry entries" not in text
    assert "144 switches" not in text


def test_api_surface_inventory_is_linked_and_readme_routes_are_current():
    docs_map = _read("docs/README.md")
    readme = _read("README.md")

    assert "(API_SURFACE.md)" in docs_map
    assert "docs/API_SURFACE.md" in readme
    # The BYOK write route is /byok/api-keys; /byok/keys never existed.
    assert "/byok/api-keys" in readme
    assert "/byok/keys" not in readme


def test_template_counts_match_source_catalog():
    template_count = len(list(_TEMPLATE_DIR.rglob("*.tex")))
    assert template_count == 61

    features = _read("docs/FEATURES.md")
    checklist = _read("docs/LAUNCH_CHECKLIST.md")
    assert "61 genuine templates" in features
    assert "contains 61 templates" in features
    assert "all **61 canonical seeded templates**" in features
    assert "**61** seeded" in features
    assert "compiles all 61" in features
    assert "63 genuine templates" not in features
    assert "contains 56 templates" not in features
    assert "**60 canonical seeded templates**" not in features
    assert "**60** seeded" not in features
    assert "compiles all 60" not in features
    assert "reported **61** templates" in checklist
