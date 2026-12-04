"""Deployment-time capacity controls, calibrated against measured workloads.

Importing this module never loads app secrets or changes running infrastructure.
The compile worker has its own explicit warm-pool contract: a minimum, a
buffer, and a hard maximum. Other engines retain the older independent
min/buffer/scaledown knobs. The FastAPI service keeps its own decorator values,
so compile-worker tuning can never warm extra API containers.
"""
from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping

# Applies to every Modal function class; a value outside this range is a
# configuration error rather than a request for unbounded capacity.
MAX_CONTAINERS_CEILING = 50
MIN_CONTAINERS_CEILING = 20
BUFFER_CONTAINERS_CEILING = 20

# Opus decision 4 (#2337): min=2, buffer=2 and an explicit ceiling. These are
# deploy-time defaults only; a deployment may override every value below.
# Explicit CPU/memory are part of the same contract: Modal's implicit 0.125
# core/128 MiB starved pdflatex and produced a 17.6x spread on identical
# source. 1.0 core / 2 GiB is the measured recommendation from the audit.
COMPILE_POOL_DEFAULTS = {
    "min_containers": 2,
    "buffer_containers": 2,
    "max_containers": 10,
    "scaledown_window": 120,
    "cpu": 1.0,
    "memory": 2048,
    # Place compile containers next to the production database and object
    # storage. Unpinned Modal functions are scheduled wherever capacity is
    # available; production was observed on eu-west/eu-south while the Neon
    # primary is in us-east-1, adding ~90 ms to every DB round trip and up to
    # 3.7 s to a finalization connection. The region remains overridable.
    "region": "us-east",
}

DEFAULT_ENGINE_REGION = "us-east"


def _integer(
    values: Mapping[str, str],
    name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = values.get(name)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        parsed = default
    else:
        try:
            parsed = int(raw)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"Invalid {name}") from exc
    if not minimum <= parsed <= maximum:
        raise ValueError(f"Invalid {name}")
    return parsed


def _optional_float(
    values: Mapping[str, str],
    name: str,
    minimum: float,
    maximum: float,
    default: float | None = None,
) -> float:
    raw = values.get(name)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if default is None:
            raise ValueError(f"Invalid {name}")
        return float(default)
    try:
        parsed = float(raw)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid {name}") from exc
    if not math.isfinite(parsed) or not minimum <= parsed <= maximum:
        raise ValueError(f"Invalid {name}")
    return parsed


def _engine_region(values: Mapping[str, str]) -> str:
    region = values.get("MODAL_ENGINE_REGION", "").strip()
    if not region:
        return DEFAULT_ENGINE_REGION
    if not re.fullmatch(r"[a-z]{2}(?:-[a-z]+){0,2}", region) or len(region) > 32:
        raise ValueError("Invalid MODAL_ENGINE_REGION")
    return region


def compile_pool_options(environment: Mapping[str, str] | None = None) -> dict:
    """Return the explicit warm-pool contract for ``run_latex_task``.

    ``min_containers`` is always warm, ``buffer_containers`` keeps burst
    containers alive briefly, and ``max_containers`` is a hard ceiling. The
    three values must be internally consistent: an operator cannot ask for
    more warm-plus-buffer containers than the ceiling permits.

    Every key is read at decorator evaluation time, so changing one requires
    redeploying the Modal app. The same snapshot is baked into the API image so
    admission control reads the exact ceiling the compile workers received.
    """
    values = os.environ if environment is None else environment
    prefix = "MODAL_LATEX_"
    options = {
        "min_containers": _integer(
            values,
            prefix + "MIN_CONTAINERS",
            COMPILE_POOL_DEFAULTS["min_containers"],
            0,
            MIN_CONTAINERS_CEILING,
        ),
        "buffer_containers": _integer(
            values,
            prefix + "BUFFER_CONTAINERS",
            COMPILE_POOL_DEFAULTS["buffer_containers"],
            0,
            BUFFER_CONTAINERS_CEILING,
        ),
        "max_containers": _integer(
            values,
            prefix + "MAX_CONTAINERS",
            COMPILE_POOL_DEFAULTS["max_containers"],
            1,
            MAX_CONTAINERS_CEILING,
        ),
        "scaledown_window": _integer(
            values,
            prefix + "SCALEDOWN_SECONDS",
            COMPILE_POOL_DEFAULTS["scaledown_window"],
            2,
            1200,
        ),
        # Explicit worker resources (#2337/#2309). Modal's decorator reads these
        # at deployment time; the API image snapshots the same values so
        # admission/health can report the exact pool the workers received.
        "cpu": _optional_float(
            values,
            prefix + "CPU",
            .25,
            16,
            default=COMPILE_POOL_DEFAULTS["cpu"],
        ),
        "memory": _integer(
            values,
            prefix + "MEMORY",
            COMPILE_POOL_DEFAULTS["memory"],
            128,
            32768,
        ),
    }
    if options["min_containers"] + options["buffer_containers"] > options["max_containers"]:
        raise ValueError("Compile warm minimum plus buffer exceeds the maximum")
    region = _engine_region(values)
    if region:
        options["region"] = region
    return options


def capacity_options(kind: str, environment: Mapping[str, str] | None = None) -> dict:
    """Return decorator options for a non-compile engine class.

    ``LATEX`` delegates to :func:`compile_pool_options` so there is one
    compile-worker contract. ORCHESTRATOR and LLM keep their independent
    min/buffer/scaledown knobs and only include ``max_containers`` when it is
    explicitly configured.
    """
    if kind == "LATEX":
        return compile_pool_options(environment)

    defaults = {"ORCHESTRATOR": (1, 180), "LLM": (0, 60)}
    if kind not in defaults:
        raise ValueError("Unknown engine capacity class")
    values = os.environ if environment is None else environment
    prefix = f"MODAL_{kind}_"

    minimum, idle = defaults[kind]
    options = {
        "min_containers": _integer(values, prefix + "MIN_CONTAINERS", minimum, 0, MIN_CONTAINERS_CEILING),
        "buffer_containers": _integer(values, prefix + "BUFFER_CONTAINERS", 0, 0, BUFFER_CONTAINERS_CEILING),
        "scaledown_window": _integer(values, prefix + "SCALEDOWN_SECONDS", idle, 2, 1200),
    }
    if prefix + "MAX_CONTAINERS" in values:
        maximum = _integer(values, prefix + "MAX_CONTAINERS", 20, 1, 100)
        if maximum < options["min_containers"]:
            raise ValueError("Engine max capacity is below its warm minimum")
        options["max_containers"] = maximum
    if (values.get(prefix + "CPU") or "").strip():
        options["cpu"] = _optional_float(values, prefix + "CPU", .25, 16)
    region = _engine_region(values)
    if region:
        options["region"] = region
    return options
