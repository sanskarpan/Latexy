"""The published audit matrix must match the current machine-readable policies."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_generator():
    spec = importlib.util.spec_from_file_location(
        "generate_capability_matrix",
        ROOT / "backend/scripts/generate_capability_matrix.py",
    )
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    return generator


def test_audit_matrix_is_current_and_structurally_complete():
    generated = _load_generator().generate()
    saved = json.loads(
        (ROOT / "docs/audits/admin-capabilities/feature-matrix.json").read_text()
    )
    assert saved == generated, "Regenerate with python backend/scripts/generate_capability_matrix.py"

    features = saved["features"]
    ids = [feature["inventoryId"] for feature in features]
    assert len(ids) == len(set(ids)) == len(features) == saved["inventoryCount"]
    nested = [
        child
        for feature in features
        for child in feature.get("subfeatures", [])
    ]
    assert len(nested) == saved["subfeatureCount"]
    assert saved["alwaysOnCount"] + saved["gateableCount"] == saved["inventoryCount"]
    assert saved["runtimeRegistryCount"] >= saved["inventoryCount"]

    for feature in features:
        if feature["gateable"]:
            assert (
                feature["serverHandlers"]
                or feature["dynamicOrServiceGates"]
                or feature["clientControls"]
            ), feature["inventoryId"]
        else:
            assert feature["baselineReason"], feature["inventoryId"]
        assert feature["verification"]["liveProviderOrManualEndToEnd"] == "not verified by this change"


def test_generated_controls_cover_every_parent_surface_without_admin_control_plane():
    matrix = _load_generator().generate()
    for feature in matrix["features"]:
        assert "frontend/src/app/admin/page.tsx" not in feature["clientControls"]
        for child in feature.get("subfeatures", []):
            assert child["inventoryId"] is None
            assert child["productInventoryId"] == feature["inventoryId"]
            assert child["parentKey"] == feature["key"]
            assert child["controlKind"] == "subfeature"
            assert child["serverHandlers"]
            assert child["clientControls"]
            assert child["key"] in feature["operationCapabilities"]
