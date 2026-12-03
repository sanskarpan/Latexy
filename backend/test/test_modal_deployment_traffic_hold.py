"""Static guards for the Modal cutover traffic hold and explicit release path."""

from __future__ import annotations

import ast
import functools
import importlib.util
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND = REPO_ROOT / "backend"
MODAL_APP = BACKEND / "modal_app.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "deploy-modal.yml"
_PHASE_SCRIPT = BACKEND / "scripts" / "modal_deployment_phase.py"
_PHASE_SPEC = importlib.util.spec_from_file_location("modal_deployment_phase", _PHASE_SCRIPT)
assert _PHASE_SPEC and _PHASE_SPEC.loader
_PHASE_MODULE = importlib.util.module_from_spec(_PHASE_SPEC)
_PHASE_SPEC.loader.exec_module(_PHASE_MODULE)


def _workflow_steps() -> list[dict]:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return workflow["jobs"]["deploy"]["steps"]


def _step(steps: list[dict], name: str) -> dict:
    return next(step for step in steps if step.get("name") == name)


def _selected_for_phase(step: dict, phase: str) -> bool:
    condition = step.get("if", "")
    phase_prefix = "steps.deployment_phase.outputs.phase == "
    phase_conditions = [part.strip() for part in condition.split("&&") if phase_prefix in part]
    return not phase_conditions or f"'{phase}'" in phase_conditions[0]


def _source_tree() -> tuple[str, ast.Module]:
    source = MODAL_APP.read_text(encoding="utf-8")
    return source, ast.parse(source)


def _decorator_name(decorator: ast.expr) -> str | None:
    if isinstance(decorator, ast.Name):
        return decorator.id
    if isinstance(decorator, ast.Call):
        if isinstance(decorator.func, ast.Attribute):
            base = decorator.func.value
            if isinstance(base, ast.Name):
                return f"{base.id}.{decorator.func.attr}"
        if isinstance(decorator.func, ast.Name):
            return decorator.func.id
    return None


def test_traffic_hold_is_baked_into_all_four_modal_images() -> None:
    _, tree = _source_tree()
    image_envs = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != "env":
            continue
        if not node.args or not isinstance(node.args[0], ast.Dict):
            continue
        keys = [key.value for key in node.args[0].keys if isinstance(key, ast.Constant)]
        if "MODAL_DEPLOYMENT_TRAFFIC_HOLD" in keys:
            image_envs.append(keys)
    assert len(image_envs) == 4  # API, LaTeX, worker and migration images.
    assert all(keys.count("MODAL_DEPLOYMENT_TRAFFIC_HOLD") == 1 for keys in image_envs)


def test_modal_source_import_defaults_held_and_gates_unheld_production_release() -> None:
    source = MODAL_APP.read_text(encoding="utf-8")
    assert "deployment_traffic_held(os.environ, source_deployment=True)" in source
    assert "Production deployment and migration are supported only through" in source
    assert "Do not use direct `modal deploy`" in source


def test_every_modal_worker_and_scheduler_entrypoint_has_the_outer_guard() -> None:
    _, tree = _source_tree()
    app_functions = []
    operation_functions = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        decorators = {_decorator_name(decorator) for decorator in node.decorator_list}
        if "app.function" in decorators:
            app_functions.append(node)
        if "operations_app.function" in decorators:
            operation_functions.append(node)

    workers = [node for node in app_functions if node.name != "fastapi_app"]
    assert len(workers) >= 20
    assert all(any(_decorator_name(decorator) == "_require_worker_dispatch" for decorator in node.decorator_list)
               for node in workers)
    assert not any(any(_decorator_name(decorator) == "_require_worker_dispatch" for decorator in node.decorator_list)
                   for node in operation_functions)
    assert {node.name for node in operation_functions} >= {
        "renderer_preflight", "migrate", "billing_preflight", "sync_templates",
    }


def test_worker_guard_rejects_held_calls_before_business_code(monkeypatch) -> None:
    authority_calls = []
    monkeypatch.setattr(
        "app.core.redis_authority.require_active_authority_sync",
        lambda: authority_calls.append("checked"),
    )
    _, tree = _source_tree()
    decorator = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_require_worker_dispatch"
    )
    isolated = ast.Module(body=[decorator], type_ignores=[])
    namespace = {"wraps": functools.wraps, "_DEPLOYMENT_TRAFFIC_HELD": True}
    exec(compile(ast.fix_missing_locations(isolated), str(MODAL_APP), "exec"), namespace)
    business_calls = []

    @namespace["_require_worker_dispatch"]
    def fake_worker():
        business_calls.append("ran")

    try:
        fake_worker()
    except RuntimeError as exc:
        assert str(exc) == "Modal deployment traffic is held; worker execution is paused"
    else:
        raise AssertionError("held worker call was admitted")
    assert business_calls == []
    assert authority_calls == []

    namespace["_DEPLOYMENT_TRAFFIC_HELD"] = False
    @namespace["_require_worker_dispatch"]
    def released_worker():
        business_calls.append("ran")

    released_worker()
    assert business_calls == ["ran"]
    assert authority_calls == ["checked"]


def test_scheduled_functions_suppress_registration_in_held_mode() -> None:
    _, tree = _source_tree()
    scheduled = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != "function":
            continue
        for keyword in node.keywords:
            if keyword.arg == "schedule":
                scheduled.append(keyword.value)
    assert len(scheduled) == 5
    assert all(
        isinstance(value, ast.IfExp)
        and isinstance(value.test, ast.Name)
        and value.test.id == "_DEPLOYMENT_TRAFFIC_HELD"
        and isinstance(value.body, ast.Constant)
        and value.body.value is None
        for value in scheduled
    )


def test_workflow_defaults_to_held_and_only_manual_release_can_open_traffic() -> None:
    source = WORKFLOW.read_text(encoding="utf-8")
    assert "traffic_mode:" in source
    assert "default: held" in source
    assert "- held\n          - release" in source
    assert "github.event_name != 'workflow_dispatch' || inputs.traffic_mode != 'release'" in source
    assert "MODAL_TRAFFIC_RELEASE_APPROVED_SHA: ${{ vars.MODAL_TRAFFIC_RELEASE_APPROVED_SHA }}" in source
    assert "github.event_name == 'workflow_run'" in source
    assert "Automatic held deployment skipped because this exact SHA is approved" in source


def test_held_cutover_then_release_uses_distinct_ordered_workflow_sequences() -> None:
    steps = _workflow_steps()
    held_phase = _PHASE_MODULE.resolve_phase("workflow_run", "")
    manual_held_phase = _PHASE_MODULE.resolve_phase("workflow_dispatch", "held")
    release_phase = _PHASE_MODULE.resolve_phase("workflow_dispatch", "release")
    assert held_phase == manual_held_phase == "held-cutover"
    assert release_phase == "held-release"

    held_names = [step.get("name", "") for step in steps if _selected_for_phase(step, held_phase)]
    release_names = [step.get("name", "") for step in steps if _selected_for_phase(step, release_phase)]
    drain = "Apply production database migrations after external drain verification"
    recheck = "Recheck billing identities after migration"
    release_guard = "Require approved SHA and healthy held candidate before release"
    deploy = "Deploy backend with a rolling update"
    identity = "Verify Modal production deployment identity"
    health = "Verify production backend health"

    assert drain in held_names and recheck in held_names
    assert held_names.index(drain) < held_names.index(recheck) < held_names.index(deploy)
    assert release_guard not in held_names

    assert release_guard in release_names
    assert drain not in release_names and recheck not in release_names
    assert release_names.index(release_guard) < release_names.index(deploy)
    assert release_names.index(deploy) < release_names.index(identity) < release_names.index(health)

    # The workflow's own phase outputs select those sequences; the initial
    # held phase must run the external gate before Alembic, while release only
    # revalidates and redeploys the already-held candidate.
    assert _step(steps, drain)["if"].endswith("steps.deployment_phase.outputs.phase == 'held-cutover'")
    assert _step(steps, recheck)["if"].endswith("steps.deployment_phase.outputs.phase == 'held-cutover'")
    assert _step(steps, release_guard)["if"].endswith("steps.deployment_phase.outputs.phase == 'held-release'")
    held_script = _step(steps, drain)["run"]
    assert "set -euo pipefail" in held_script
    assert held_script.index("python scripts/verify_modal_drain.py") < held_script.index(
        "modal run --env main modal_app.py::migrate"
    )

    release_script = _step(steps, release_guard)["run"]
    assert 'verify_modal_deployment_identity.py --environment main --expected-sha "$DEPLOY_SHA"' in release_script
    expected_health = {"/health": "healthy", "/readyz": "ready", "/jobs/health": "healthy"}
    assert all(f"check_health {path} {status}" in release_script for path, status in expected_health.items())
    assert release_script.index("check_health /jobs/health healthy") < release_script.index(
        "modal_deployment_phase.py authorize-release"
    )


def test_invalid_phase_or_candidate_evidence_cannot_migrate_or_release() -> None:
    phase_error = _PHASE_MODULE.DeploymentPhaseError
    with pytest.raises(phase_error):
        _PHASE_MODULE.resolve_phase("workflow_dispatch", "unexpected")
    with pytest.raises(phase_error):
        _PHASE_MODULE.resolve_phase("workflow_run", "release")

    common = {
        "event_name": "workflow_dispatch",
        "traffic_mode": "release",
        "candidate_sha": "a" * 40,
        "approved_sha": "a" * 40,
        "observed_sha": "a" * 40,
        "held_health_verified": True,
    }
    assert _PHASE_MODULE.authorize_release(**common)["status"] == "release_authorized"
    for changes in (
        {"event_name": "workflow_run", "traffic_mode": ""},
        {"traffic_mode": "held"},
        {"approved_sha": "b" * 40},
        {"observed_sha": "b" * 40},
        {"held_health_verified": False},
    ):
        with pytest.raises(phase_error):
            _PHASE_MODULE.authorize_release(**(common | changes))

    steps = _workflow_steps()
    phase_step = _step(steps, "Resolve deployment phase")
    drain = _step(steps, "Apply production database migrations after external drain verification")
    release_guard = _step(steps, "Require approved SHA and healthy held candidate before release")
    assert steps.index(phase_step) < steps.index(drain)
    assert steps.index(phase_step) < steps.index(release_guard)
    assert "python backend/scripts/modal_deployment_phase.py resolve" in phase_step["run"]


def test_operator_pointer_and_phase_documentation_states_the_actual_limits() -> None:
    schema_doc = (REPO_ROOT / "docs" / "operations" / "schema-cutover-compatibility.md").read_text()
    handoff = (REPO_ROOT / "docs" / "HANDOFF.md").read_text()
    for doc in (schema_doc, handoff):
        normalized = " ".join(doc.split())
        assert "trusted operator-pointer gate, not verified external drain evidence" in normalized
        assert "arbitrary nonempty reference" in normalized
        assert "does not fetch" in normalized and "authenticate" in normalized
        assert "queued" in normalized and "in-flight" in normalized
        assert "change freeze" in normalized
    assert "separate Modal stop and" not in schema_doc
    assert "release phase skips the old-App pointer/state gate and Alembic migration" in handoff
    assert "does not repeat the old-App drain gate or database migration" in " ".join(schema_doc.split())


def test_postdeploy_health_checks_verify_the_selected_hold_header() -> None:
    source = WORKFLOW.read_text(encoding="utf-8")
    health = source[source.index("Verify production backend health"):]
    assert 'local expected_hold="$MODAL_DEPLOYMENT_TRAFFIC_HOLD"' in health
    assert "x-latexy-deployment-hold" in health
    assert "check_health /health healthy" in health
    assert "check_health /readyz ready" in health
    assert "check_health /jobs/health healthy" in health


def test_automatic_and_manual_migrations_require_external_drain_and_current_app_readback() -> None:
    source = WORKFLOW.read_text(encoding="utf-8")
    automatic = source.index("  workflow_run:")
    manual = source.index("  workflow_dispatch:")
    phase_step = source.index("Resolve deployment phase")
    release_guard = source.index("Require approved SHA and healthy held candidate before release")
    cutover_gate = source.index("Require schema cutover and recovery approval")
    migration = source.index("Apply production database migrations after external drain verification")
    deploy = source.index("Deploy backend with a rolling update")

    assert automatic < manual < phase_step < release_guard < cutover_gate < migration < deploy
    migration_block_end = source.index("\n      - name:", migration + 1)
    migration_block = source[migration:migration_block_end]
    assert "steps.deployment_phase.outputs.phase == 'held-cutover'" in migration_block
    assert "steps.deployment_phase.outputs.phase == 'held-release'" in source[release_guard:cutover_gate]
    assert "MODAL_DRAIN_PROCEDURE_APPROVED_FOR_SHA: ${{ vars.MODAL_DRAIN_PROCEDURE_APPROVED_FOR_SHA }}" in migration_block
    assert "MODAL_DRAIN_PROCEDURE_APP_ID: ${{ vars.MODAL_DRAIN_PROCEDURE_APP_ID }}" in migration_block
    assert "MODAL_DRAIN_PROCEDURE_COMPLETED_AT: ${{ vars.MODAL_DRAIN_PROCEDURE_COMPLETED_AT }}" in migration_block
    assert "MODAL_DRAIN_PROCEDURE_EVIDENCE_REFERENCE: ${{ vars.MODAL_DRAIN_PROCEDURE_EVIDENCE_REFERENCE }}" in migration_block
    verifier = migration_block.index("python scripts/verify_modal_drain.py")
    alembic = migration_block.index("modal run --env main modal_app.py::migrate")
    assert verifier < alembic
    assert migration_block.index("--expected-deploy-sha \"$DEPLOY_SHA\"") < alembic
    assert "--max-age-seconds 300" in migration_block
    assert "Modal App name/ID/state queries" in source[cutover_gate:migration]
    assert "stop-and-record" not in source
    assert "modal app stop" not in source
    assert "runner.temp" not in migration_block
    assert "github.event_name == 'workflow_run'" in source[:migration]
    assert 'python -m pip install "modal==1.5.4"' in source[:migration]
    assert "continue-on-error" not in source[cutover_gate:deploy]
    assert "always()" not in source[cutover_gate:deploy]


def test_release_gate_and_recovery_barriers_are_preserved_ahead_of_the_readonly_gate() -> None:
    source = WORKFLOW.read_text(encoding="utf-8")
    release_guard = source.index("Require approved SHA and healthy held candidate before release")
    billing = source.index("Validate read-only billing rollout safety")
    cutover = source.index("Require schema cutover and recovery approval")
    drain_gate = source.index("Apply production database migrations after external drain verification")
    deploy = source.index("Deploy backend with a rolling update")
    assert release_guard < billing < cutover < drain_gate < deploy
    assert "steps.deployment_phase.outputs.phase == 'held-release'" in source[release_guard:billing]
    assert 'MODAL_TRAFFIC_RELEASE_APPROVED_SHA' in source[release_guard:billing]
    assert "modal_deployment_phase.py authorize-release" in source[release_guard:billing]
    assert "MODAL_RECOVERY_VERIFIED_FOR_SHA" in source[cutover:drain_gate]


def test_llm_override_secret_is_optional_and_appended_after_base() -> None:
    source = MODAL_APP.read_text(encoding="utf-8")
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "MODAL_LLM_OVERRIDE_SECRET_NAME" in source
    assert "_llm_override_secrets" in source
    assert "[*_base_secrets, *_llm_override_secrets, _redis_secret]" in source
    assert "MODAL_LLM_OVERRIDE_SECRET_NAME: ${{ vars.MODAL_LLM_OVERRIDE_SECRET_NAME }}" in workflow
    # Remote imports must see the same label as the local deploy command, or
    # Modal rejects the function with "8 dependencies but 9 object ids".
    assert "_llm_override_secret_binding_env" in source
    assert source.count("**_llm_override_secret_binding_env") >= 4


def test_canonical_ci_lookup_falls_back_to_recent_runs_for_manual_dispatches() -> None:
    validation = _step(
        _workflow_steps(), "Validate immutable main revision and canonical CI success"
    )
    script = validation["run"]
    assert "Canonical CI run found via the recent-runs fallback." in script
    assert "actions/runs?per_page=100" in script
    assert '.path == ".github/workflows/ci.yml"' in script
    assert '.head_branch == "main"' in script
    assert '.conclusion == "success"' in script


def test_local_approval_precheck_precedes_modal_work_and_retains_the_full_gate() -> None:
    steps = _workflow_steps()
    early = _step(steps, "Reject absent or stale cutover approval inputs")
    phase = _step(steps, "Resolve deployment phase")
    full = _step(steps, "Require schema cutover and recovery approval")
    assert steps.index(phase) < steps.index(early)
    for name in (
        "Validate renderer deployment inputs", "Install pinned Modal CLI",
        "Require approved SHA and healthy held candidate before release",
        "Validate read-only billing rollout safety", "Check renderer configuration before migrations",
    ):
        assert steps.index(early) < steps.index(_step(steps, name)) < steps.index(full)
    assert early["if"] == full["if"] == "steps.freshness.outputs.current == 'true'"
    assert early["run"] == "python backend/scripts/check_modal_schema_cutover.py --approvals-only"
    assert full["run"] == "python backend/scripts/check_modal_schema_cutover.py"
    keys = ("MODAL_SCHEMA_CUTOVER_APPROVED_SHA", "MODAL_FORWARD_ROLLBACK_SHA", "MODAL_RECOVERY_VERIFIED_FOR_SHA")
    assert early["env"] == {key: "${{ vars." + key + " }}" for key in keys}
    assert all(early["env"][key] == full["env"][key] for key in keys)
    for step in (early, full):
        assert "continue-on-error" not in step
        assert all(_selected_for_phase(step, phase_name) for phase_name in ("held-cutover", "held-release"))
    assert steps.index(full) < steps.index(_step(steps, "Apply production database migrations after external drain verification"))
    assert steps.index(full) < steps.index(_step(steps, "Deploy backend with a rolling update"))
