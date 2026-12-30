"""
Guards against the class of bug that caused P0 outages #954 and #956.

Production runs on Modal (``backend/modal_app.py``), not docker-compose and not
k8s. Every one of those outages was the same shape: code that is correct in local
dev and wrong on Modal, on a deployment path with no test coverage at all. Before
this file, ``grep -rn 'DEPLOY_TARGET|modal' backend/test`` returned nothing.

These tests are deliberately STATIC — they parse ``modal_app.py`` with ``ast``
rather than importing it, because ``modal`` is not in requirements-dev.lock (it is a
deploy-time CLI tool) and importing the module would try to build images. That
keeps them runnable on every PR in normal CI, which is the whole point: a check
that only runs at deploy time would not have caught either outage.

Where a gap is known and not yet fixed, it is listed in an explicit waiver set
with a reason. The waivers are asserted to be exact: adding a new gap fails, and
fixing one without removing it from the waiver also fails, so the list cannot rot.
"""

from __future__ import annotations

import ast
import base64
import contextlib
import io
import os
import re
import subprocess
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
MODAL_APP = BACKEND / "modal_app.py"
WORKERS = BACKEND / "app" / "workers"
DOCKERFILE = BACKEND / "Dockerfile"
DEPLOY_WORKFLOW = BACKEND.parent / ".github" / "workflows" / "deploy-modal.yml"


# ── helpers ──────────────────────────────────────────────────────────────────


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _extract_modal_string_constant(name: str) -> str:
    """Extract one literal from modal_app.py without importing Modal or building images."""
    tree = _parse(MODAL_APP)
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if any(isinstance(target, ast.Name) and target.id == name for target in node.targets):
            value = ast.literal_eval(node.value)
            assert isinstance(value, str), f"{name} must remain a string literal"
            return value
    raise AssertionError(f"modal_app.py has no literal {name}")


def _extract_optional_billing_secret_name():
    """Compile only the pure validator, without importing Modal or building images."""
    tree = _parse(MODAL_APP)
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_validated_optional_billing_secret_name"
    )
    isolated = ast.Module(body=[ast.Import(names=[ast.alias(name="re")]), function], type_ignores=[])
    namespace: dict[str, object] = {}
    exec(compile(ast.fix_missing_locations(isolated), str(MODAL_APP), "exec"), namespace)
    return namespace["_validated_optional_billing_secret_name"]


def _evaluate_backend_dir(is_local: bool) -> Path:
    """Evaluate only the path assignment with Modal state stubbed."""
    from types import SimpleNamespace

    tree = _parse(MODAL_APP)
    assignment = next(
        node for node in tree.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_BACKEND_DIR" for target in node.targets)
    )
    isolated = ast.Module(
        body=[ast.ImportFrom(module="pathlib", names=[ast.alias(name="Path")], level=0), assignment],
        type_ignores=[],
    )
    namespace = {
        "modal": SimpleNamespace(is_local=lambda: is_local),
        "__file__": "/checkout/backend/modal_app.py",
    }
    exec(compile(ast.fix_missing_locations(isolated), str(MODAL_APP), "exec"), namespace)
    return namespace["_BACKEND_DIR"]


def test_modal_backend_dir_uses_baked_path_only_in_remote_runtime():
    assert _evaluate_backend_dir(is_local=True) == Path("/checkout/backend")
    assert _evaluate_backend_dir(is_local=False) == Path("/backend")


def test_optional_modal_billing_secret_is_validated_before_selected_redis_overlay():
    validator = _extract_optional_billing_secret_name()
    assert validator(None) is None
    assert validator("") is None
    assert validator("latexy-live-billing") == "latexy-live-billing"
    for invalid in (" leading", "trailing ", "../secret", "bad/name", "x" * 65):
        with pytest.raises(ValueError, match="valid Modal secret label"):
            validator(invalid)

    tree = _parse(MODAL_APP)
    ignore_assignment = next(
        node for node in tree.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_IGNORE" for target in node.targets)
    )
    ignored = ast.literal_eval(ignore_assignment.value)
    assert "**/temp/**" in ignored
    assert "**/.venv/**" in ignored
    assert "**/.pytest_cache/**" in ignored

    secrets_assignment = next(
        node for node in tree.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_base_secrets" for target in node.targets)
    )
    assert [call.args[0].value for call in ast.walk(secrets_assignment)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Attribute)
            and isinstance(call.func.value.value, ast.Name)
            and call.func.value.value.id == "modal"
            and call.func.value.attr == "Secret"
            and call.func.attr == "from_name"] == [
                "latexy-backend-secrets", "latexy-storage", "latexy-posthog",
                "latexy-resend-webhook",
            ]
    runtime_secrets = next(
        node for node in tree.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_secrets" for target in node.targets)
    )
    assert isinstance(runtime_secrets.value, ast.List)
    assert isinstance(runtime_secrets.value.elts[0], ast.Starred)
    assert isinstance(runtime_secrets.value.elts[0].value, ast.Name)
    assert runtime_secrets.value.elts[0].value.id == "_base_secrets"
    assert isinstance(runtime_secrets.value.elts[1], ast.Starred)
    assert isinstance(runtime_secrets.value.elts[1].value, ast.Name)
    assert runtime_secrets.value.elts[1].value.id == "_llm_override_secrets"
    assert isinstance(runtime_secrets.value.elts[2], ast.Name)
    assert runtime_secrets.value.elts[2].id == "_redis_secret"
    api_secrets_assignment = next(
        node for node in tree.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_api_secrets" for target in node.targets)
    )
    assert (isinstance(api_secrets_assignment.value, ast.List)
            and len(api_secrets_assignment.value.elts) == 2
            and isinstance(api_secrets_assignment.value.elts[0], ast.Starred)
            and isinstance(api_secrets_assignment.value.elts[0].value, ast.Name)
            and api_secrets_assignment.value.elts[0].value.id == "_base_secrets"
            and isinstance(api_secrets_assignment.value.elts[1], ast.Starred)
            and isinstance(api_secrets_assignment.value.elts[1].value, ast.Name)
            and api_secrets_assignment.value.elts[1].value.id == "_llm_override_secrets")
    overlay = next(
        node for node in tree.body if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name) and node.test.id == "_billing_secret_name"
    )
    assert any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name) and node.func.value.id == "_api_secrets"
        and node.func.attr == "append"
        and len(node.args) == 1 and isinstance(node.args[0], ast.Call)
        and isinstance(node.args[0].func, ast.Attribute)
        and isinstance(node.args[0].func.value, ast.Attribute)
        and isinstance(node.args[0].func.value.value, ast.Name)
        and node.args[0].func.value.value.id == "modal"
        and node.args[0].func.value.attr == "Secret"
        and node.args[0].func.attr == "from_name"
        and len(node.args[0].args) == 1
        and isinstance(node.args[0].args[0], ast.Name)
        and node.args[0].args[0].id == "_billing_secret_name"
        for node in ast.walk(overlay)
    )
    redis_append = next(
        node for node in tree.body if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and isinstance(node.value.func.value, ast.Name)
        and node.value.func.value.id == "_api_secrets"
        and node.value.func.attr == "append"
        and node.value.args and isinstance(node.value.args[0], ast.Name)
        and node.value.args[0].id == "_redis_secret"
    )
    assert overlay.lineno < redis_append.lineno
    binding_env = next(
        node for node in tree.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_billing_secret_binding_env"
                for target in node.targets)
    )
    assert any(
        isinstance(key, ast.Constant) and key.value == "MODAL_BILLING_SECRET_NAME"
        and isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or)
        and len(value.values) == 2
        and isinstance(value.values[0], ast.Name)
        and value.values[0].id == "_billing_secret_name"
        and isinstance(value.values[1], ast.Constant) and value.values[1].value == ""
        for key, value in zip(binding_env.value.keys, binding_env.value.values)
    )
    image_assignments = {
        name: next(
            node for node in tree.body if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
        )
        for name in ("api_image", "latex_image", "worker_image", "migrate_image")
    }
    for name, assignment in image_assignments.items():
        assert any(
            isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            and call.func.attr == "env" and call.args
            and isinstance(call.args[0], ast.Dict)
            and any(key is None and isinstance(value, ast.Name)
                    and value.id == "_billing_secret_binding_env"
                    for key, value in zip(call.args[0].keys, call.args[0].values))
            and any(key is None and isinstance(value, ast.Name)
                    and value.id == "_redis_secret_binding_env"
                    for key, value in zip(call.args[0].keys, call.args[0].values))
            for call in ast.walk(assignment)
        ), f"{name} does not snapshot the Modal billing secret name into its image environment"
    functions = {
        node.name: node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    def function_binding(name):
        bindings = [
            (decorator.func.value.id, keyword.value.id)
            for decorator in functions[name].decorator_list
            if isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and isinstance(decorator.func.value, ast.Name)
            and decorator.func.attr == "function"
            for keyword in decorator.keywords
            if keyword.arg == "secrets" and isinstance(keyword.value, ast.Name)
        ]
        assert len(bindings) == 1, name
        return bindings[0]

    expected_secret_bindings = {
        "run_latex_task": ("app", "_secrets"),
        "renderer_preflight": ("operations_app", "_api_secrets"),
        "billing_preflight": ("operations_app", "_api_secrets"),
        "migrate": ("operations_app", "_operations_secrets"),
        "freeze_redis_recovery": ("operations_app", "_operations_secrets"),
        "handover_redis_recovery": ("operations_app", "_operations_secrets"),
        "sync_templates": ("operations_app", "_secrets"),
        "fastapi_app": ("app", "_api_secrets"),
    }
    for name, expected in expected_secret_bindings.items():
        assert function_binding(name) == expected, name
    all_function_bindings = {}
    for name, function in functions.items():
        for decorator in function.decorator_list:
            if (not isinstance(decorator, ast.Call)
                    or not isinstance(decorator.func, ast.Attribute)
                    or not isinstance(decorator.func.value, ast.Name)
                    or decorator.func.attr != "function"):
                continue
            secrets = [keyword.value.id for keyword in decorator.keywords
                       if keyword.arg == "secrets" and isinstance(keyword.value, ast.Name)]
            if secrets:
                assert len(secrets) == 1, name
                all_function_bindings[name] = (decorator.func.value.id, secrets[0])
    api_secret_functions = {
        name for name, binding in all_function_bindings.items() if binding[1] == "_api_secrets"
    }
    assert api_secret_functions == {"renderer_preflight", "billing_preflight", "fastapi_app"}
    assert all(binding[1] in {"_secrets", "_operations_secrets"} for name, binding in all_function_bindings.items()
               if name not in api_secret_functions)
    assert {name for name, binding in all_function_bindings.items() if binding[1] == "_operations_secrets"} == {
        "migrate", "freeze_redis_recovery", "handover_redis_recovery",
    }
    assert {name for name, binding in all_function_bindings.items() if binding[0] == "operations_app"} == {
        "renderer_preflight", "billing_preflight", "migrate", "sync_templates", "freeze_redis_recovery",
        "handover_redis_recovery",
    }
    assert all(binding[0] == "app" for name, binding in all_function_bindings.items()
               if name not in {"renderer_preflight", "billing_preflight", "migrate", "sync_templates", "freeze_redis_recovery",
                               "handover_redis_recovery"})
    fastapi_decorator = next(
        decorator for decorator in functions["fastapi_app"].decorator_list
        if isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and isinstance(decorator.func.value, ast.Name)
        and decorator.func.value.id == "app"
        and decorator.func.attr == "function"
    )
    assert any(
        keyword.arg == "min_containers"
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value == 1
        for keyword in fastapi_decorator.keywords
    )
    workflow = DEPLOY_WORKFLOW.read_text(encoding="utf-8")
    assert "MODAL_BILLING_SECRET_NAME: ${{ vars.MODAL_BILLING_SECRET_NAME }}" in workflow


def _extract_modal_shell_encoder():
    """Extract only the encoder so this test never imports modal_app.py."""
    tree = _parse(MODAL_APP)
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_encode_shell_script"
    )
    isolated = ast.Module(
        body=[ast.Import(names=[ast.alias(name="base64")]), function],
        type_ignores=[],
    )
    namespace: dict[str, object] = {}
    exec(compile(ast.fix_missing_locations(isolated), str(MODAL_APP), "exec"), namespace)
    encoder = namespace["_encode_shell_script"]
    assert callable(encoder)
    return encoder


def _modal_function_names(app_name: str = "app") -> set[str]:
    """Functions registered on the selected serving or operator App."""
    names = set()
    for node in ast.walk(_parse(MODAL_APP)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            target = dec.func if isinstance(dec, ast.Call) else dec
            if (isinstance(target, ast.Attribute) and target.attr == "function"
                    and isinstance(target.value, ast.Name) and target.value.id == app_name):
                names.add(node.name)
    return names


def _modal_apt_packages() -> dict[str, set[str]]:
    """image variable name -> set of apt packages it installs.

    Resolves any splatted module-level list (``*_APT_BASE``, ``*_APT_LATEX``, ...)
    by reading that list literal too, so grouping packages into a shared constant
    does not blind the check.
    """
    tree = _parse(MODAL_APP)

    # Every module-level list-of-strings, by name, so a splat can be resolved.
    constants: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.List):
            continue
        for t in node.targets:
            if isinstance(t, ast.Name):
                constants[t.id] = {
                    e.value for e in node.value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)
                }

    image_nodes: dict[str, ast.expr] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name) or not target.id.endswith("_image"):
            continue
        image_nodes[target.id] = node.value

    def resolve_image(name: str, resolving: set[str] | None = None) -> set[str]:
        """Resolve apt packages inherited from a named base image expression."""
        resolving = set(resolving or ())
        if name in resolving:
            raise AssertionError(f"cyclic Modal image definition involving {name}")
        resolving.add(name)

        value = image_nodes[name]
        pkgs: set[str] = set()
        # Walk the builder chain looking for .apt_install(...)
        for call in ast.walk(value):
            if not isinstance(call, ast.Call):
                continue
            fn = call.func
            if not (isinstance(fn, ast.Attribute) and fn.attr == "apt_install"):
                continue
            for arg in call.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    pkgs.add(arg.value)
                elif isinstance(arg, ast.Starred) and isinstance(arg.value, ast.Name):
                    pkgs |= constants.get(arg.value.id, set())

        # An image can be derived from another named image, for example
        # ``latex_image = texlive_image.pip_install(...)``. Resolve that base so
        # a refactor which shares a real toolchain cannot look like a missing
        # package, while each final image still gets checked independently.
        inherited = {node.id for node in ast.walk(value) if isinstance(node, ast.Name) and node.id in image_nodes}
        for parent in inherited:
            pkgs |= resolve_image(parent, resolving)
        return pkgs

    return {name: resolve_image(name) for name in image_nodes}


def _dispatch_sites() -> list[tuple[str, str, bool]]:
    """(module, enclosing function, has_modal_branch) for each Celery dispatch.

    A "dispatch" is a ``.apply_async(`` or ``.delay(`` call. The Modal branch is
    the established ``if os.environ.get("DEPLOY_TARGET") == "modal":`` guard that
    calls ``modal_dispatch.spawn``.
    """
    sites = []
    for path in sorted(WORKERS.glob("*.py")):
        tree = _parse(path)
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            dispatches = [
                c
                for c in ast.walk(fn)
                if isinstance(c, ast.Call)
                and isinstance(c.func, ast.Attribute)
                and c.func.attr in {"apply_async", "delay"}
            ]
            if not dispatches:
                continue
            src = ast.get_source_segment(path.read_text(encoding="utf-8"), fn) or ""
            has_modal = "DEPLOY_TARGET" in src and '"modal"' in src and "spawn(" in src
            sites.append((path.name, fn.name, has_modal))
    return sites


def test_modal_delivery_synchronizes_templates_and_assets_after_deploy():
    """New source templates must become usable without a manual production repair."""
    workflow = DEPLOY_WORKFLOW.read_text(encoding="utf-8")
    deploy = workflow.index('modal deploy --env main --strategy rolling --tag "$DEPLOY_SHA" modal_app.py::app')
    sync = workflow.index("modal run --env main modal_app.py::sync_templates")
    backfill = workflow.index("modal run --env main scripts/backfill_template_assets.py")
    health = workflow.index("Verify production backend health")
    catalog = workflow.index("Verify source template catalog and assets")

    assert deploy < sync < backfill < health < catalog
    assert "sync_templates" in _modal_function_names("operations_app")

    tree = _parse(MODAL_APP)
    sync_fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "sync_templates")
    source = ast.get_source_segment(MODAL_APP.read_text(encoding="utf-8"), sync_fn) or ""
    assert "app.scripts.seed_templates" in source


# ── 1. task dispatch parity ──────────────────────────────────────────────────

# Dispatchers that still have no Modal branch, and therefore never run in
# production. Each entry is a real, tracked gap — not an approval.
KNOWN_UNWIRED_DISPATCHERS = set()


def test_every_dispatcher_has_a_modal_branch():
    """A Celery dispatch with no Modal branch silently never runs in production.

    On Modal there is no Celery worker process at all — modal_app.py wraps each
    task in an App function and the submit helper must route to it. A helper
    that only calls ``apply_async`` enqueues to a broker with no consumer, so the
    caller gets a job id for work that will never happen.
    """
    unwired = {(mod, fn) for mod, fn, has_modal in _dispatch_sites() if not has_modal}

    new = unwired - KNOWN_UNWIRED_DISPATCHERS
    assert not new, (
        "New Celery dispatcher(s) with no Modal branch — these will silently never "
        f"run in production: {sorted(new)}. Add an "
        '`if os.environ.get("DEPLOY_TARGET") == "modal": spawn(...)` branch and a '
        "matching App function in backend/modal_app.py."
    )

    fixed = KNOWN_UNWIRED_DISPATCHERS - unwired
    assert not fixed, (
        f"These dispatchers now have a Modal branch: {sorted(fixed)}. "
        "Remove them from KNOWN_UNWIRED_DISPATCHERS so the waiver list stays honest."
    )


def test_every_spawned_function_exists_in_modal_app():
    """``spawn("run_x_task", ...)`` must name a real Modal App function.

    A typo here fails only in production, and only at dispatch time.
    """
    declared = _modal_function_names()
    spawned: set[str] = set()
    for path in sorted(BACKEND.glob("app/**/*.py")):
        for m in re.finditer(r'spawn\(\s*["\']([A-Za-z0-9_]+)["\']', path.read_text(encoding="utf-8")):
            spawned.add(m.group(1))

    assert spawned, "no spawn() call sites found — the detection regex is stale"
    missing = spawned - declared
    assert not missing, (
        f"spawn() targets with no matching App function in modal_app.py: {sorted(missing)}. "
        f"Declared: {sorted(declared)}"
    )


def test_modal_task_apply_never_initializes_configured_result_backend():
    """Modal's in-process Task.apply must use DisabledBackend, even with rediss configured.

    ``task_ignore_result`` alone is insufficient: Celery's eager tracer still
    accesses ``task.backend`` before invoking the task body. A production secret
    containing a rediss URL without Celery's query parameters exposed this by
    aborting every Modal wrapper during RedisBackend construction.
    """
    import subprocess
    import sys

    script = """
from app.core.celery_app import celery_app
from app.workers import email_worker

async def no_op(*args, **kwargs):
    return None

email_worker._async_send_job_failure = no_op
result = email_worker.send_job_failure_email.apply(
    kwargs={
        "user_id": "00000000-0000-0000-0000-000000000000",
        "job_type": "latex_compilation",
        "job_id": "modal-backend-regression",
    },
    throw=True,
)
assert result.successful()
assert celery_app.conf.result_backend == "disabled://"
assert type(celery_app.backend).__name__ == "DisabledBackend"
"""
    env = {
        **os.environ,
        "PYTHONPATH": str(BACKEND),
        "SKIP_ENV_VALIDATION": "true",
        "DEPLOY_TARGET": "modal",
        "CELERY_BROKER_URL": "redis://localhost:6379/0",
        # Deliberately invalid for Celery RedisBackend. The test only passes if
        # Modal never constructs that backend.
        "CELERY_RESULT_BACKEND": "rediss://example.invalid:6380/0",
    }
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=BACKEND.parent,
        env=env,
        capture_output=True,
        text=True,
        # Worker imports include tracing integrations on a cold test image.
        timeout=60,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


# ── 2. native dependency parity ──────────────────────────────────────────────


def _dockerfile_apt_packages() -> set[str]:
    text = DOCKERFILE.read_text(encoding="utf-8")
    pkgs = set()
    for block in re.findall(r"apt-get install[^\n]*((?:\n[^\n]*\\)*\n[^\n]*)", text):
        for line in block.splitlines():
            token = line.strip().rstrip("\\").strip()
            if token and not token.startswith("&&") and not token.startswith("-"):
                pkgs.add(token)
    return pkgs


# Packages backend/Dockerfile installs that the Modal images legitimately omit.
DOCKERFILE_ONLY_PACKAGES = {
    # Dockerfile-only build/runtime plumbing, not used by application code.
    "build-essential",
    "libpq-dev",
    "gcc",
    "g++",
    "curl",
    "ca-certificates",
    "gnupg",
    "git",
    "wget",
    "python3-dev",
    "pkg-config",
    # LaTeX lives in latex_image, which is asserted separately below.
    "texlive-latex-base",
    "texlive-latex-recommended",
    "texlive-latex-extra",
    "texlive-fonts-recommended",
    "texlive-fonts-extra",
    "texlive-science",
    "texlive-xetex",
    "texlive-luatex",
    "texlive-pictures",
    "texlive-lang-european",
    "latexmk",
    "lmodern",
    "fonts-liberation",
}


def test_ocr_native_deps_present_in_the_image_that_parses_uploads():
    """tesseract/poppler are shelled out to by the parsers, which run in the API container.

    ``backend/Dockerfile`` installs tesseract-ocr and poppler-utils; the Modal
    images do not. Uploading a screenshot of a resume, or a scanned image-only
    PDF, therefore fails in production only — the local box has both binaries on
    PATH, so it is green in dev and in the compose image.
    """
    images = _modal_apt_packages()
    api = images.get("api_image", set())
    required = {"tesseract-ocr", "poppler-utils"}
    missing = required - api
    assert not missing, (
        f"api_image is missing {sorted(missing)}, but backend/app/parsers shells out to them "
        "(image_parser.py -> pytesseract/pdf2image, pdf_parser.py -> OCR fallback) and uploads "
        "are parsed in the API container. Add them to _APT_BASE in backend/modal_app.py."
    )


def test_latex_image_has_every_engine_the_app_allows():
    """Every compiler in ALLOWED_LATEX_COMPILERS must exist in latex_image."""
    from app.core.config import settings

    images = _modal_apt_packages()
    latex = images.get("latex_image", set())
    engine_pkg = {
        "pdflatex": "texlive-latex-extra",
        "xelatex": "texlive-xetex",
        "lualatex": "texlive-luatex",
        "latexmk": "latexmk",
    }
    for engine in settings.ALLOWED_LATEX_COMPILERS:
        pkg = engine_pkg.get(engine)
        if pkg is None:
            pytest.fail(
                f"ALLOWED_LATEX_COMPILERS offers {engine!r} but this test does not know which "
                "apt package provides it — add it to engine_pkg and to latex_image."
            )
        assert pkg in latex, (
            f"{engine!r} is offered to users via ALLOWED_LATEX_COMPILERS but latex_image does not install {pkg!r}."
        )


def test_latex_image_contains_the_offline_cjk_contract():
    """B54a/B54c must not rely on a developer font or runtime download."""
    latex = _modal_apt_packages().get("latex_image", set())
    assert {
        "texlive-lang-chinese",
        "texlive-lang-japanese",
        "texlive-lang-korean",
        "texlive-lang-arabic",
        "texlive-lang-english",
        "fonts-noto-cjk",
        "fonts-noto-core",
    } <= latex


def test_latex_image_contains_the_offline_europecv_locale_contract():
    """europecv's class is in texlive-latex-extra; Babel locale data stays offline."""
    latex = _modal_apt_packages().get("latex_image", set())
    assert {"texlive-latex-extra", "texlive-lang-european", "texlive-lang-greek"} <= latex


def test_europecv_system_font_is_explicit_in_every_renderer_image():
    """fontspec resolves Heros through fontconfig, not just TeX's font files."""
    template = (BACKEND / "app/data/templates/regional/europecv.tex").read_text(encoding="utf-8")
    assert r"\setmainfont{TeX Gyre Heros}" in template
    images = _modal_apt_packages()
    for image in ("texlive_image", "api_image", "latex_image"):
        assert "fonts-texgyre" in images[image], f"{image} lacks EuropeCV's system font"
    for filename in ("Dockerfile", "Dockerfile.prod"):
        assert re.search(r"^\s*fonts-texgyre\s+\\$", (BACKEND / filename).read_text(), re.MULTILINE), (
            f"{filename} lacks EuropeCV's explicit system-font package"
        )


def test_multilingual_adapter_packages_are_explicit_not_transitive_assumptions():
    """Pin the Debian ownership of every generated adapter in all images."""
    latex = _modal_apt_packages().get("latex_image", set())
    ownership = {
        "ctex.sty": "texlive-lang-chinese",
        "luatexja-fontspec.sty": "texlive-lang-japanese",
        # luatexko is part of texlive-luatex on Debian Bookworm; the Korean
        # collection is still explicit for its language resources/fonts.
        "luatexko.sty": "texlive-luatex",
    }
    for adapter, package in ownership.items():
        assert package in latex, f"{adapter} must be supplied explicitly by {package}"
    for path in (BACKEND / "Dockerfile", BACKEND / "Dockerfile.prod"):
        text = path.read_text(encoding="utf-8")
        for package in set(ownership.values()) | {"texlive-lang-korean"}:
            assert package in text, f"{path.name} is missing explicit multilingual package {package}"


def test_modal_latex_image_prewarms_the_same_closed_mixed_font_contract():
    """Modal and local images must warm the same LuaTeX script/font surface."""
    modal = MODAL_APP.read_text(encoding="utf-8")
    local = (BACKEND / "Dockerfile.tex-engine").read_text(encoding="utf-8")
    required = (
        "TEXMFVAR",
        "TEXMFCACHE",
        "fc-cache --force --system-only",
        "luaotfload-tool --update --force",
        "luatexja-fontspec",
        "Noto Sans CJK JP",
        "polyglossia",
        "Noto Naskh Arabic",
        "Noto Sans Hebrew",
        "Noto Sans Devanagari Bold",
        "ItalicFeatures={FakeSlant=0.15}",
        "BoldItalicFeatures={FakeSlant=0.15}",
        r"\textenglish{email@example.com •}",
        "sleep 125",
        "-no-shell-escape -recorder -interaction=batchmode -halt-on-error",
    )
    for fragment in required:
        assert fragment in modal, f"Modal cache probe is missing {fragment!r}"
        assert fragment in local, f"Local cache probe is missing {fragment!r}"
    tree = _parse(MODAL_APP)
    image = next(node.value for node in tree.body if isinstance(node, ast.Assign)
                 and any(isinstance(target, ast.Name) and target.id == "texlive_image" for target in node.targets))
    calls = []
    while isinstance(image, ast.Call) and isinstance(image.func, ast.Attribute):
        calls.append((image.func.attr, [ast.unparse(arg) for arg in image.args]))
        image = image.func.value
    calls.reverse()
    warm = next(i for i, (method, args) in enumerate(calls)
                if method == "run_commands" and args == ["_INSTALL_ATKINSON", "_WARM_TEX_CACHE_COMMAND"])
    final = next(i for i, (method, args) in enumerate(calls)
                 if method == "run_commands" and args == ["'python3 /opt/latexy-format-build/scripts/build_trusted_render_formats.py'", "_WRITE_RENDERER_FINGERPRINT_COMMAND"])
    assert warm < final
    between = calls[warm + 1:final]
    assert any(method == "add_local_file" and "build_trusted_render_formats.py" in " ".join(args) for method, args in between)
    assert any(method == "add_local_file" and "managed_preamble.py" in " ".join(args) for method, args in between)
    assert "write_renderer_fingerprint.py" in modal
    assert modal.index("fc-cache --force --system-only") < modal.index("lualatex -no-shell-escape")
    assert local.index("fc-cache --force --system-only") < local.index("lualatex -no-shell-escape")


def test_modal_warmup_encoder_roundtrips_multiline_control_characters():
    """The Dockerfile transport must preserve arbitrary shell-script bytes."""
    encode = _extract_modal_shell_encoder()
    script = (
        "#!/bin/sh\n"
        "set -eu\n"
        "value='quotes \" and $() and \\\\backslash'\n"
        "printf 'line one\nline two\t\x01 • हिंदी\n'\n"
    )

    command = encode(script)
    match = re.fullmatch(r"printf '%s' '([A-Za-z0-9+/=]+)' \| base64 -d \| sh", command)
    assert match, "the serialized command must be a one-line base64 shell wrapper"
    assert base64.b64decode(match.group(1)).decode("utf-8") == script

    warmup_command = encode(_extract_modal_string_constant("_WARM_TEX_CACHE"))
    assert "\n" not in warmup_command
    assert warmup_command.startswith("printf '%s' '")


def test_modal_warmup_encoder_executes_and_propagates_shell_failure():
    """The wrapper must run the decoded script and retain its non-zero status."""
    encode = _extract_modal_shell_encoder()

    success = subprocess.run(
        ["/bin/sh", "-c", encode("set -eu\nprintf 'warmup-ok\\n'\n")],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert success.returncode == 0
    assert success.stdout == "warmup-ok\n"

    failure = subprocess.run(
        ["/bin/sh", "-c", encode("set -eu\nfalse\nprintf 'unreachable'\n")],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert failure.returncode != 0
    assert failure.stdout == ""


def test_production_dockerfile_contains_the_same_mixed_language_runtime():
    """Self-hosted production must carry the English hyphenation patterns too."""
    production = (BACKEND / "Dockerfile.prod").read_text(encoding="utf-8")
    for package in (
        "texlive-luatex",
        "texlive-lang-chinese",
        "texlive-lang-japanese",
        "texlive-lang-korean",
        "texlive-lang-arabic",
        "texlive-lang-european",
        "texlive-lang-greek",
        "texlive-lang-english",
        "fonts-noto-cjk",
        "fonts-noto-core",
    ):
        assert package in production, f"Dockerfile.prod is missing multilingual package {package}"


def test_no_new_dockerfile_runtime_package_is_missing_from_modal():
    """Catch the next tesseract-style divergence between Dockerfile and Modal."""
    images = _modal_apt_packages()
    everywhere = set().union(*images.values()) if images else set()
    missing = _dockerfile_apt_packages() - everywhere - DOCKERFILE_ONLY_PACKAGES
    assert not missing, (
        f"backend/Dockerfile installs {sorted(missing)} but no Modal image does. Either add them "
        "to backend/modal_app.py or, if they are genuinely build-only, list them in "
        "DOCKERFILE_ONLY_PACKAGES with a reason."
    )


# ── 3. the engine gate (guards outage #956) ──────────────────────────────────


@pytest.mark.parametrize(
    "topology,env,cgroup,expected",
    [
        # Modal: gVisor, texlive baked into the image, no docker CLI. This is the
        # exact combination that broke every production compile in #956.
        ("modal", {"DEPLOY_TARGET": "modal", "ENVIRONMENT": "production"}, "", True),
        ("k8s", {"ENVIRONMENT": "production", "KUBERNETES_SERVICE_HOST": "10.0.0.1"}, "", True),
        ("docker", {"ENVIRONMENT": "production"}, "0::/docker/abc123", True),
        ("bare-host-dev", {"ENVIRONMENT": "development"}, "0::/init.scope", True),
        # The one case the gate exists for: production, on a shared host, not
        # containerised, not opted in.
        ("bare-host-prod", {"ENVIRONMENT": "production"}, "0::/init.scope", False),
    ],
)
def test_local_engine_gate_across_real_topologies(monkeypatch, topology, env, cgroup, expected):
    """The in-process engine must be allowed everywhere it is the intended path.

    #956: ``running_in_container()`` looked for docker/kubepods cgroup markers,
    which gVisor does not carry, so the production gate refused every compile.
    """
    from app.services import latex_service

    for key in ("DEPLOY_TARGET", "ENVIRONMENT", "KUBERNETES_SERVICE_HOST", "ALLOW_LOCAL_LATEX_ENGINE"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(latex_service.settings, "DEPLOY_TARGET", env.get("DEPLOY_TARGET", "local"))
    monkeypatch.setattr(latex_service.settings, "ENVIRONMENT", env.get("ENVIRONMENT", "development"), raising=False)
    # Running this test in Docker must not override the modeled bare-host case.
    original_exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda path: False if path.as_posix() in {
        "/.dockerenv", "/run/.containerenv",
    } else original_exists(path))
    monkeypatch.setattr(Path, "read_text", lambda self, **kw: cgroup, raising=False)

    assert latex_service.local_engine_allowed() is expected, (
        f"topology {topology!r}: expected local_engine_allowed() == {expected}. "
        "A False here on a containerised topology means every compile fails on deploy."
    )


def test_recorder_allowlist_covers_fontconfig():
    """LuaLaTeX reads /etc/fonts via fontconfig; the allowlist must not reject it.

    The read-confinement allowlist is applied to the kpathsea recorder output. On a
    Debian image lualatex records ~50 files under /etc/fonts/, so omitting it fails
    an otherwise-successful compile with a security error blaming the user's
    document. pdflatex and xelatex do not touch it, which is why this is invisible
    until someone selects LuaLaTeX.
    """
    from app.services.latex_service import _ENGINE_TEXMF_ROOTS

    assert any(root.startswith("/etc/fonts") for root in _ENGINE_TEXMF_ROOTS), (
        "/etc/fonts is not in the recorder allowlist. fontconfig is consulted by "
        "lualatex on every Debian-based image, so LuaLaTeX compiles will be rejected."
    )


# ── 4. boot safety (guards outage #954) ──────────────────────────────────────


def test_importing_the_app_never_raises_when_optional_providers_are_unset():
    """Import-time asserts take the whole service down, not just one feature.

    #954: an email-transport assert ran at auth-module load and threw in
    production when RESEND_API_KEY was unset, crashing every auth route including
    sign-in and get-session. Optional providers must degrade, never raise at import.
    """
    import importlib
    import subprocess
    import sys

    env = {
        **os.environ,
        "ENVIRONMENT": "production",
        "DEPLOY_TARGET": "modal",
        # Everything optional, unset — the shape of a fresh deploy where someone
        # forgot a key in the Modal secret.
        "RESEND_API_KEY": "",
        "OPENAI_API_KEY": "",
        "ANTHROPIC_API_KEY": "",
        "DODO_TEST_API_KEY": "",
        "DODO_TEST_WEBHOOK_KEY": "",
        "SENTRY_DSN": "",
        "GITHUB_CLIENT_ID": "",
        "DROPBOX_APP_KEY": "",
        "SKIP_ENV_VALIDATION": "true",
    }
    importlib  # referenced for clarity; the import happens in the subprocess
    result = subprocess.run(
        [sys.executable, "-c", "import app.main"],
        cwd=str(BACKEND),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, (
        "Importing app.main raised with optional providers unset. In production this "
        "is a total outage, not a degraded feature.\n"
        f"stderr tail:\n{result.stderr[-2500:]}"
    )


# ── 5. scheduled work (periodic tasks have no Modal runner) ──────────────────


# Beat entries with no Modal counterpart, and why that is acceptable.
SCHEDULE_WAIVERS = {
    # Pure observability sampling, every 20s. A Modal function per 20s tick would
    # cost more than the metric is worth; queue depth is meaningless there anyway,
    # since Modal does not use the Celery broker to dispatch.
    "sample-queue-depths": "Celery-broker-specific metric; no broker on Modal",
}


def test_beat_schedule_entries_are_accounted_for_on_modal():
    """Modal has no Celery beat, so every beat entry needs a Modal schedule.

    Without one, nothing periodic runs in production: temp-file cleanup, the
    expired-job reaper, the MinIO orphan pruner (which lives inside the
    expired-job task) and the weekly digest are all inert.

    Each beat entry is matched to a scheduled Modal function by the task it
    invokes, so renaming a Modal wrapper cannot silently orphan an entry.
    """
    from app.core.celery_app import celery_app

    scheduled = dict(celery_app.conf.beat_schedule or {})
    assert scheduled, "beat_schedule is empty — this guard is no longer meaningful"

    tree = _parse(MODAL_APP)

    # Task callables invoked inside a function that declares a schedule. A
    # scheduled fan-out may spawn an independently callable runner, so follow
    # those local ``runner.spawn()`` edges before collecting its worker import.
    function_nodes = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    scheduled_tasks: set[str] = set()

    def collect_task_imports(function_name: str, seen: set[str]) -> set[str]:
        if function_name in seen:
            return set()
        seen.add(function_name)
        node = function_nodes.get(function_name)
        if node is None:
            return set()
        imports = {
            alias.name
            for sub in ast.walk(node)
            if isinstance(sub, ast.ImportFrom)
            for alias in sub.names
        }
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call) or not isinstance(sub.func, ast.Attribute):
                continue
            if sub.func.attr != "spawn" or not isinstance(sub.func.value, ast.Name):
                continue
            imports.update(collect_task_imports(sub.func.value.id, seen))
        return imports

    for node in function_nodes.values():
        # Read the decorator AST rather than its source: get_source_segment on a
        # FunctionDef excludes the decorator lines.
        has_schedule = any(
            isinstance(dec, ast.Call) and any(kw.arg == "schedule" for kw in dec.keywords)
            for dec in node.decorator_list
        )
        if has_schedule:
            scheduled_tasks.update(collect_task_imports(node.name, set()))

    missing = {}
    for key, entry in scheduled.items():
        if key in SCHEDULE_WAIVERS:
            continue
        task_path = entry.get("task", "")
        task_fn = task_path.rsplit(".", 1)[-1]
        if task_fn not in scheduled_tasks:
            missing[key] = task_path

    assert not missing, (
        f"beat_schedule entries with no scheduled Modal function: {missing}. "
        "Nothing periodic runs on Modal without one — add an @app.function with "
        "schedule=modal.Period(...)/modal.Cron(...) that calls the same task, or "
        "waive it in SCHEDULE_WAIVERS with a reason."
    )

    stale = set(SCHEDULE_WAIVERS) - set(scheduled)
    assert not stale, f"SCHEDULE_WAIVERS names beat entries that no longer exist: {sorted(stale)}."


def _scheduled_function_nodes() -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    tree = _parse(MODAL_APP)
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            isinstance(dec, ast.Call) and any(kw.arg == "schedule" for kw in dec.keywords)
            for dec in node.decorator_list
        )
    }


def test_modal_scheduled_function_budget_and_cadences_are_explicit():
    """Keep all seven maintenance tasks under Modal's five-schedule limit."""
    scheduled = _scheduled_function_nodes()
    expected = {
        "scheduled_cleanup_expired_jobs": {
            "image": "worker_image",
            "timeout": 900,
            "schedule": "modal.Period(hours=1)",
        },
        "scheduled_cleanup_temp_files": {
            "image": "latex_image",
            "timeout": 600,
            "schedule": "modal.Period(minutes=30)",
        },
        "scheduled_five_minute_maintenance": {
            "image": "worker_image",
            "timeout": 120,
            "schedule": "modal.Period(minutes=5)",
        },
        "scheduled_minute_recovery": {
            "image": "worker_image",
            "timeout": 120,
            "schedule": "modal.Period(minutes=1)",
        },
        "scheduled_weekly_digest": {
            "image": "worker_image",
            "timeout": 300,
            "schedule": 'modal.Cron("0 9 * * 1")',
        },
    }
    assert set(scheduled) == set(expected)
    assert len(scheduled) <= 5

    for name, contract in expected.items():
        node = scheduled[name]
        decorator = next(
            dec
            for dec in node.decorator_list
            if isinstance(dec, ast.Call)
            and isinstance(dec.func, ast.Attribute)
            and dec.func.attr == "function"
        )
        keywords = {keyword.arg: keyword.value for keyword in decorator.keywords}
        assert isinstance(keywords["image"], ast.Name)
        assert keywords["image"].id == contract["image"], name
        assert isinstance(keywords["timeout"], ast.Constant)
        assert keywords["timeout"].value == contract["timeout"], name
        expected_schedule = ast.parse(contract["schedule"], mode="eval").body
        actual_schedule = keywords["schedule"]
        assert isinstance(actual_schedule, ast.IfExp), name
        assert isinstance(actual_schedule.test, ast.Name), name
        assert actual_schedule.test.id == "_DEPLOYMENT_TRAFFIC_HELD", name
        assert isinstance(actual_schedule.body, ast.Constant) and actual_schedule.body.value is None, name
        assert ast.dump(actual_schedule.orelse) == ast.dump(expected_schedule), name


def test_health_runner_is_unscheduled_and_all_maintenance_runners_are_registered():
    """The health runner must not consume a sixth Modal schedule slot."""
    tree = _parse(MODAL_APP)
    functions = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    assert "scheduled_health_check" not in functions
    health_runner = functions["run_scheduled_health_check"]
    assert not any(
        isinstance(dec, ast.Call) and any(kw.arg == "schedule" for kw in dec.keywords)
        for dec in health_runner.decorator_list
    )

    maintenance_runners = {
        "scheduled_cleanup_expired_jobs",
        "scheduled_cleanup_temp_files",
        "run_scheduled_health_check",
        "scheduled_weekly_digest",
        "scheduled_tracker_notifications",
        "scheduled_comment_mention_recovery",
        "scheduled_document_email_recovery",
        "run_scheduled_daily_metrics_refresh",
        "run_scheduled_posthog_propagation",
    }
    assert maintenance_runners <= set(functions)

    for name in maintenance_runners:
        node = functions[name]
        app_decorators = [
            dec
            for dec in node.decorator_list
            if isinstance(dec, ast.Call)
            and isinstance(dec.func, ast.Attribute)
            and isinstance(dec.func.value, ast.Name)
            and dec.func.value.id == "app"
            and dec.func.attr == "function"
        ]
        assert len(app_decorators) == 1, name

    health_keywords = {
        keyword.arg: keyword.value
        for keyword in next(
            dec
            for dec in health_runner.decorator_list
            if isinstance(dec, ast.Call)
            and isinstance(dec.func, ast.Attribute)
            and isinstance(dec.func.value, ast.Name)
            and dec.func.value.id == "app"
            and dec.func.attr == "function"
        ).keywords
    }
    assert isinstance(health_keywords["image"], ast.Name)
    assert health_keywords["image"].id == "worker_image"
    assert isinstance(health_keywords["timeout"], ast.Constant)
    assert health_keywords["timeout"].value == 300

    fanout = functions["scheduled_five_minute_maintenance"]
    health_spawns = [
        node
        for node in ast.walk(fanout)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "spawn"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "run_scheduled_health_check"
    ]
    assert len(health_spawns) == 1
    assert any(
        isinstance(node, ast.Constant)
        and node.value == "run_scheduled_health_check"
        for node in ast.walk(fanout)
    )


def _run_fanout_wrapper_case(
    wrapper_name: str,
    children: tuple[str, str],
    failing: set[str],
) -> tuple[list[str], list[str], BaseException | None, str]:
    """Execute one decorator-free fan-out wrapper against fake Modal handles.

    This deliberately compiles only the selected function body. It cannot import
    Modal, initialize Redis, contact a provider, or deploy anything, while still
    exercising the actual try/except and aggregate-failure control flow.
    """
    tree = _parse(MODAL_APP)
    function = next(
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == wrapper_name
    )
    function.decorator_list = []

    attempts: list[str] = []
    initialized: list[str] = []

    class FakeModalFunction:
        def __init__(self, name: str):
            self.name = name

        def spawn(self) -> None:
            attempts.append(self.name)
            if self.name in failing:
                raise RuntimeError("untrusted provider detail must not escape")

    namespace: dict[str, object] = {
        "_init_worker_redis": lambda: initialized.append("initialized"),
        **{name: FakeModalFunction(name) for name in children},
    }
    isolated = ast.Module(body=[function], type_ignores=[])
    exec(compile(ast.fix_missing_locations(isolated), str(MODAL_APP), "exec"), namespace)

    raised: BaseException | None = None
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        try:
            namespace[wrapper_name]()
        except BaseException as exc:  # test the wrapper's public failure signal exactly
            raised = exc
    return attempts, initialized, raised, output.getvalue()


def test_modal_scheduled_fanouts_attempt_both_children_and_signal_spawn_failures():
    """First, second, and both spawn failures cannot hide a sibling or report success."""
    expected = {
        "scheduled_five_minute_maintenance": (
            "run_scheduled_health_check",
            "run_scheduled_daily_metrics_refresh",
            "scheduled_tracker_notifications",
            "run_scheduled_admin_alert_evaluation",
            "run_scheduled_posthog_propagation",
        ),
        "scheduled_minute_recovery": (
            "run_scheduled_job_reaper",
            "scheduled_comment_mention_recovery",
            "scheduled_document_email_recovery",
        ),
    }
    for wrapper_name, children in expected.items():
        for failing in (set(), *({child} for child in children), set(children)):
            attempts, initialized, raised, output = _run_fanout_wrapper_case(
                wrapper_name, children, failing
            )
            assert attempts == list(children), (wrapper_name, failing)
            assert initialized == ["initialized"], (wrapper_name, failing)
            if not failing:
                assert raised is None
                assert output == ""
                continue

            assert isinstance(raised, RuntimeError)
            assert set(failing) <= set(str(raised).rsplit(": ", 1)[-1].split(","))
            assert "untrusted provider detail" not in str(raised)
            assert "untrusted provider detail" not in output


def test_modal_scheduled_fanouts_isolate_each_child_spawn():
    """A failed or hung child must not suppress its same-cadence sibling."""
    tree = _parse(MODAL_APP)
    functions = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    expected = {
        "scheduled_five_minute_maintenance": (
            "run_scheduled_health_check",
            "run_scheduled_daily_metrics_refresh",
            "scheduled_tracker_notifications",
            "run_scheduled_admin_alert_evaluation",
            "run_scheduled_posthog_propagation",
        ),
        "scheduled_minute_recovery": (
            "run_scheduled_job_reaper",
            "scheduled_comment_mention_recovery",
            "scheduled_document_email_recovery",
        ),
    }
    expected_try_counts = {
        "scheduled_five_minute_maintenance": 5,
        "scheduled_minute_recovery": 4,  # reaper + three recovery/sampling branches
    }
    for wrapper_name, children in expected.items():
        wrapper = functions[wrapper_name]
        try_nodes = [node for node in ast.walk(wrapper) if isinstance(node, ast.Try)]
        assert len(try_nodes) == expected_try_counts[wrapper_name], wrapper_name
        for child in children:
            child_spawns = [
                node
                for node in ast.walk(wrapper)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "spawn"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == child
            ]
            assert len(child_spawns) == 1, (wrapper_name, child)
            assert any(child_spawns[0] in ast.walk(node) for node in try_nodes), (wrapper_name, child)

        appended_failures = {
            call.args[0].value
            for call in ast.walk(wrapper)
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "append"
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "spawn_failures"
            and len(call.args) == 1
            and isinstance(call.args[0], ast.Constant)
        }
        expected_failures = set(children)
        if wrapper_name == "scheduled_minute_recovery":
            expected_failures.add("sample_queue_depths")
        assert appended_failures == expected_failures, wrapper_name
        assert any(
            isinstance(node, ast.Raise)
            and isinstance(node.exc, ast.Call)
            and isinstance(node.exc.func, ast.Name)
            and node.exc.func.id == "RuntimeError"
            for node in ast.walk(wrapper)
        ), wrapper_name

    # The fan-out wrappers return quickly; each independently callable child
    # retains its own 300-second deadline and worker image.
    for child in {
        "run_scheduled_health_check",
        "run_scheduled_posthog_propagation",
        "scheduled_tracker_notifications",
        "scheduled_comment_mention_recovery",
        "scheduled_document_email_recovery",
    }:
        node = functions[child]
        assert not any(
            isinstance(dec, ast.Call) and any(kw.arg == "schedule" for kw in dec.keywords)
            for dec in node.decorator_list
        )
        timeout_values = [
            kw.value.value
            for dec in node.decorator_list
            if isinstance(dec, ast.Call)
            for kw in dec.keywords
            if kw.arg == "timeout" and isinstance(kw.value, ast.Constant)
        ]
        assert timeout_values == [300], (child, timeout_values)
        image_values = [
            kw.value.id
            for dec in node.decorator_list
            if isinstance(dec, ast.Call)
            for kw in dec.keywords
            if kw.arg == "image" and isinstance(kw.value, ast.Name)
        ]
        assert image_values == ["worker_image"], (child, image_values)


def test_scheduled_functions_initialize_worker_redis():
    """Every scheduled Modal function must call _init_worker_redis().

    The cleanup/health/digest tasks publish job events as their first action, so
    an uninitialized worker Redis makes get_worker_redis() raise and the task
    aborts before doing any work — and .apply(throw=False) swallows the error, so
    the scheduled function reports success while the reaper/pruner never runs.
    A scheduled container is always a fresh process, so it must init Redis itself
    (unlike the API container, which does it at lifespan). Requiring the call on
    every scheduled function is safe (the init is idempotent) and catches this
    silent-no-op regression that the schedule-existence guard above cannot see.
    """
    tree = _parse(MODAL_APP)
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        has_schedule = any(
            isinstance(dec, ast.Call) and any(kw.arg == "schedule" for kw in dec.keywords)
            for dec in node.decorator_list
        )
        if not has_schedule:
            continue
        calls_init = any(
            isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "_init_worker_redis"
            for sub in ast.walk(node)
        )
        if not calls_init:
            offenders.append(node.name)

    assert not offenders, (
        f"scheduled Modal functions missing _init_worker_redis(): {offenders}. "
        "Their dispatched tasks publish events on a fresh container whose worker "
        "Redis is uninitialized → get_worker_redis() raises and the task no-ops "
        "silently. Add _init_worker_redis() as the first call."
    )


def test_job_workers_have_explicit_timeout_and_bounded_retry_policy():
    """A hard container kill must have an explicit Modal retry policy."""
    tree = _parse(MODAL_APP)
    functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    job_workers = {
        "run_latex_task",
        "run_orchestrator_task",
        "run_llm_task",
        "run_ats_task",
        "run_jd_analysis_task",
        "run_deep_analyze_task",
        "run_embed_resume_task",
        "run_cover_letter_task",
        "run_interview_prep_task",
        "run_github_import_task",
        "run_document_conversion_task",
        "run_auto_save_task",
    }
    for name in job_workers:
        decorator = next(
            dec
            for dec in functions[name].decorator_list
            if isinstance(dec, ast.Call)
            and isinstance(dec.func, ast.Attribute)
            and isinstance(dec.func.value, ast.Name)
            and dec.func.value.id == "app"
            and dec.func.attr == "function"
        )
        keywords = {keyword.arg: keyword.value for keyword in decorator.keywords}
        assert "timeout" in keywords, name
        assert isinstance(keywords.get("retries"), ast.Name), name
        assert keywords["retries"].id == "_JOB_WORKER_RETRY_POLICY", name

    policy = next(
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_JOB_WORKER_RETRY_POLICY"
                for target in node.targets)
    )
    retries_call = policy.value
    assert isinstance(retries_call, ast.Call)
    assert isinstance(retries_call.func, ast.Attribute)
    assert retries_call.func.attr == "Retries"
    retry_kwargs = {keyword.arg: keyword.value for keyword in retries_call.keywords}
    assert retry_kwargs["max_retries"].value >= 1


def test_run_cleanup_task_initializes_worker_redis_before_dispatch():
    """The admin cleanup path must not silently abort before reaping."""
    tree = _parse(MODAL_APP)
    function = next(
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "run_cleanup_task"
    )
    calls_init = any(
        isinstance(sub, ast.Call)
        and isinstance(sub.func, ast.Name)
        and sub.func.id == "_init_worker_redis"
        for sub in ast.walk(function)
    )
    assert calls_init, "run_cleanup_task must call _init_worker_redis() before .apply()"


def test_minute_recovery_spawns_the_fast_job_reaper():
    tree = _parse(MODAL_APP)
    wrapper = next(
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "scheduled_minute_recovery"
    )
    reaper_spawns = [
        node
        for node in ast.walk(wrapper)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "spawn"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "run_scheduled_job_reaper"
    ]
    assert len(reaper_spawns) == 1
    reaper_runner = next(
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "run_scheduled_job_reaper"
    )
    assert any(
        isinstance(sub, ast.Call)
        and isinstance(sub.func, ast.Name)
        and sub.func.id == "_init_worker_redis"
        for sub in ast.walk(reaper_runner)
    )


def test_five_minute_maintenance_spawns_daily_metrics_refresh():
    """The production scheduler must run the daily rollup on Modal."""
    tree = _parse(MODAL_APP)
    wrapper = next(
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "scheduled_five_minute_maintenance"
    )
    refresh_spawns = [
        node
        for node in ast.walk(wrapper)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "spawn"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "run_scheduled_daily_metrics_refresh"
    ]
    assert len(refresh_spawns) == 1
    runner = next(
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "run_scheduled_daily_metrics_refresh"
    )
    assert any(
        isinstance(sub, ast.Call)
        and isinstance(sub.func, ast.Name)
        and sub.func.id == "_init_worker_redis"
        for sub in ast.walk(runner)
    )
    assert any(
        isinstance(sub, ast.ImportFrom)
        and sub.module == "app.workers.cleanup_worker"
        and any(alias.name == "refresh_daily_metrics_task" for alias in sub.names)
        for sub in ast.walk(runner)
    )


# ── 6. production settings are discoverable ──────────────────────────────────


def _localhost_or_empty_default(field) -> bool:
    """Whether this setting's default would silently misbehave in production."""
    default = field.default
    if default is None:
        return True
    if isinstance(default, str):
        if default == "":
            return True
        return bool(re.search(r"localhost|127\.0\.0\.1|::1", default))
    return False


def test_env_example_documents_settings_whose_default_breaks_in_production():
    """A setting defaulting to empty-or-localhost, undocumented, is a latent outage.

    This is the precise shape of both P0s and of the quota near-miss: ``RESEND_API_KEY``
    defaults to empty (so the boot assert fired), and ``REDIS_CACHE_URL`` defaults to
    ``redis://localhost:6379/1`` while the production validator only checks
    ``REDIS_URL``. A setting with a genuinely safe default (a timeout, a pool size, a
    feature flag) is deliberately not flagged — the point is signal, not a wall of names.
    """
    from app.core.config import Settings

    documented = set(
        re.findall(
            r"^\s*#?\s*([A-Z][A-Z0-9_]+)\s*=",
            (BACKEND / ".env.example").read_text(encoding="utf-8"),
            re.M,
        )
    )
    risky = {name for name, field in Settings.model_fields.items() if _localhost_or_empty_default(field)}

    # Locked-in list of currently-undocumented risky settings. Shrink it, never grow it.
    KNOWN_UNDOCUMENTED = {
        "ADMIN_EMAIL",
        "ADMIN_EMAILS",
        "ADMIN_SECRET_KEY",
        "FRONTEND_URL",
        "UPSTASH_REDIS_REST_TOKEN",
        "UPSTASH_REDIS_REST_URL",
        "DROPBOX_APP_KEY",
        "DROPBOX_APP_SECRET",
        "DROPBOX_REDIRECT_URI",
        "MENDELEY_CLIENT_ID",
        "MENDELEY_CLIENT_SECRET",
        "MENDELEY_REDIRECT_URI",
        "ZOTERO_CLIENT_KEY",
        "ZOTERO_CLIENT_SECRET",
        "ZOTERO_REDIRECT_URI",
        "GITHUB_OAUTH_REDIRECT_URI",
        "GEOIP_PROVIDER_URL",
        "LANGUAGETOOL_URL",
        "LANGUAGETOOL_LOCAL_URL",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "OTEL_RESOURCE_ATTRIBUTES",
        "REDIS_CACHE_URL",
        "STUDENT_EMAIL_ALLOWED_SUFFIXES",
    }
    new_gaps = sorted(risky - documented - KNOWN_UNDOCUMENTED)
    assert not new_gaps, (
        f"Settings that default to empty-or-localhost but are absent from "
        f"backend/.env.example: {new_gaps}. Production has no other source of truth for "
        "what the Modal secret must contain, and these defaults fail silently there."
    )
