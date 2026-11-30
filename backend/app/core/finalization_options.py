"""Rollback switches for compile finalization stage A (#2337).

Stage A only overlaps independent work: pdftotext extraction with object
uploads, and geometry projection with object uploads.  Terminal publication
still happens strictly after both branches join, so exactly-once and
artifact-before-terminal invariants are unchanged.  The switch exists so an
operator can revert to the serial ordering in one deployment if a storage or
extraction dependency behaves unexpectedly.
"""
from __future__ import annotations

import os
from collections.abc import Mapping

_DISABLED = {"0", "false", "no", "off"}


def finalize_stage_a_enabled(environ: Mapping[str, str] | None = None) -> bool:
    values = os.environ if environ is None else environ
    return str(values.get("LATEXY_FINALIZE_STAGE_A", "1")).strip().lower() not in _DISABLED
