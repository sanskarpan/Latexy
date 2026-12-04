import ast
from pathlib import Path

import pytest

from app.core.engine_capacity import (
    COMPILE_POOL_DEFAULTS,
    capacity_options,
    compile_pool_options,
)

MODAL_APP = Path(__file__).resolve().parents[1] / "modal_app.py"


def _function(tree: ast.Module, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    return next(
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    )


def _app_function_decorator(function: ast.FunctionDef, app: str = "app") -> ast.Call:
    return next(
        decorator for decorator in function.decorator_list
        if isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and isinstance(decorator.func.value, ast.Name)
        and decorator.func.value.id == app
        and decorator.func.attr == "function"
    )


def test_compile_pool_defaults_are_explicit_and_bounded():
    assert COMPILE_POOL_DEFAULTS == {
        "min_containers": 2,
        "buffer_containers": 2,
        "max_containers": 10,
        "scaledown_window": 120,
        "cpu": 1.0,
        "memory": 2048,
        "region": "us-east",
    }
    assert compile_pool_options({}) == {
        "min_containers": 2,
        "buffer_containers": 2,
        "max_containers": 10,
        "scaledown_window": 120,
        "cpu": 1.0,
        "memory": 2048,
        "region": "us-east",
    }


def test_compile_pool_reads_environment_and_keeps_api_settings_separate():
    options = compile_pool_options({
        "MODAL_LATEX_MIN_CONTAINERS": "3",
        "MODAL_LATEX_BUFFER_CONTAINERS": "1",
        "MODAL_LATEX_MAX_CONTAINERS": "12",
        "MODAL_LATEX_SCALEDOWN_SECONDS": "300",
        "MODAL_LATEX_CPU": "2",
        "MODAL_LATEX_MEMORY": "4096",
        "MODAL_ENGINE_REGION": "us-east",
    })
    assert options == {
        "min_containers": 3,
        "buffer_containers": 1,
        "max_containers": 12,
        "scaledown_window": 300,
        "cpu": 2.0,
        "memory": 4096,
        "region": "us-east",
    }
    # API-prefixed values must not leak into compile worker capacity.
    assert compile_pool_options({"MODAL_API_MIN_CONTAINERS": "9"}) == {
        "min_containers": 2,
        "buffer_containers": 2,
        "max_containers": 10,
        "scaledown_window": 120,
        "cpu": 1.0,
        "memory": 2048,
        "region": "us-east",
    }
    assert compile_pool_options({"MODAL_ENGINE_REGION": "eu-west"})["region"] == "eu-west"


def test_latex_capacity_class_delegates_to_the_compile_pool():
    assert capacity_options("LATEX", {}) == compile_pool_options({})
    assert capacity_options("LLM", {})["min_containers"] == 0
    assert capacity_options("ORCHESTRATOR", {})["region"] == "us-east"
    assert capacity_options("LLM", {"MODAL_ENGINE_REGION": "us-west"})["region"] == "us-west"


@pytest.mark.parametrize("values", [
    {"MODAL_LATEX_MIN_CONTAINERS": "-1"},
    {"MODAL_LATEX_BUFFER_CONTAINERS": "1000"},
    {"MODAL_LATEX_MAX_CONTAINERS": "0"},
    {"MODAL_LATEX_MAX_CONTAINERS": "51"},
    {"MODAL_LATEX_MIN_CONTAINERS": "9", "MODAL_LATEX_MAX_CONTAINERS": "8"},
    {"MODAL_LATEX_MIN_CONTAINERS": "6", "MODAL_LATEX_BUFFER_CONTAINERS": "5", "MODAL_LATEX_MAX_CONTAINERS": "10"},
    {"MODAL_LATEX_CPU": "nan"},
    {"MODAL_LATEX_CPU": "inf"},
    {"MODAL_LATEX_CPU": "0"},
    {"MODAL_LATEX_MEMORY": "64"},
    {"MODAL_LATEX_MEMORY": "127"},
    {"MODAL_LATEX_MEMORY": "32769"},
    {"MODAL_LATEX_MEMORY": "unbounded"},
    {"MODAL_LATEX_MEMORY": "not-a-number"},
    {"MODAL_LATEX_SCALEDOWN_SECONDS": "1"},
    {"MODAL_ENGINE_REGION": "us-east\nprivate"},
])
def test_invalid_capacity_cannot_silently_change_deployment(values):
    with pytest.raises(ValueError):
        compile_pool_options(values)


def test_modal_compile_worker_decorator_receives_compile_pool_options():
    tree = ast.parse(MODAL_APP.read_text(encoding="utf-8"), filename=str(MODAL_APP))
    decorator = _app_function_decorator(_function(tree, "run_latex_task"))
    spreads = [
        keyword for keyword in decorator.keywords
        if keyword.arg is None
        and isinstance(keyword.value, ast.Call)
        and isinstance(keyword.value.func, ast.Name)
        and keyword.value.func.id == "compile_pool_options"
    ]
    assert len(spreads) == 1, "run_latex_task must expand the explicit compile pool"
    assert not any(
        isinstance(keyword.value, ast.Call)
        and isinstance(keyword.value.func, ast.Name)
        and keyword.value.func.id == "capacity_options"
        for keyword in decorator.keywords
    )


def test_api_service_keeps_its_own_decorator_capacity():
    tree = ast.parse(MODAL_APP.read_text(encoding="utf-8"), filename=str(MODAL_APP))
    decorator = _app_function_decorator(_function(tree, "fastapi_app"))
    assert any(
        keyword.arg == "min_containers"
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value == 1
        for keyword in decorator.keywords
    )
    assert any(
        keyword.arg == "region"
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value == "us-east"
        for keyword in decorator.keywords
    )
    assert not any(
        keyword.arg is None
        and isinstance(keyword.value, ast.Call)
        and isinstance(keyword.value.func, ast.Name)
        and keyword.value.func.id == "compile_pool_options"
        for keyword in decorator.keywords
    )
