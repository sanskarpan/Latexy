"""Honest compiler identity extraction from logs or executable probes.

Version strings only come from observed compiler banners/logs, known trusted
render profiles, or an explicit ``--version`` probe of the exact native binary.
When none is available the field stays ``None`` instead of being guessed.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

_COMPILER_BANNER_RE = re.compile(
    r"(?im)^\s*This is\s+(?P<engine>[^\r\n,]{1,80}),\s*Version\s+(?P<version>[^\s()]{1,120})"
)
_COMPILER_PROBE_RE = re.compile(
    r"(?im)^\s*(?:pdfTeX|LuaHBTeX|LuaTeX|XeTeX)\s+v?(?P<version>[0-9][A-Za-z0-9.+_-]{0,80})"
)
_VERSION_SHAPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_()-]{0,119}$")


def _bounded_version(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or len(candidate) > 120:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in candidate):
        return None
    if _VERSION_SHAPE_RE.fullmatch(candidate) is None:
        return None
    return candidate


def compiler_version_from_log_text(text: str | None) -> str | None:
    """Extract the first TeX engine banner version from bounded log text."""

    if not isinstance(text, str):
        return None
    for line in text[:16384].splitlines()[:32]:
        match = _COMPILER_BANNER_RE.search(line)
        if match:
            return _bounded_version(match.group("version"))
    return None


def compiler_version_from_log_file(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        with path.open("rb") as handle:
            head = handle.read(16384)
    except OSError:
        return None
    return compiler_version_from_log_text(head.decode("utf-8", "replace"))


def compiler_version_from_probe_output(output: bytes | str | None) -> str | None:
    if isinstance(output, bytes):
        text = output.decode("utf-8", "replace")
    elif isinstance(output, str):
        text = output
    else:
        return None
    match = _COMPILER_BANNER_RE.search(text[:16384])
    if match:
        version = _bounded_version(match.group("version"))
        if version:
            return version
    match = _COMPILER_PROBE_RE.search(text[:16384])
    if match:
        return _bounded_version(match.group("version"))
    return None


def probe_compiler_version(compiler: str) -> str | None:
    """Ask the native compiler executable for its version; never guess."""

    if compiler not in {"pdflatex", "xelatex", "lualatex"}:
        return None
    binary = shutil.which(compiler)
    if not binary:
        return None
    try:
        completed = subprocess.run(
            [binary, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=2,
            check=False,
        )
    except Exception:
        return None
    if not isinstance(completed.returncode, int) or completed.returncode != 0:
        return None
    return compiler_version_from_probe_output(completed.stdout)


def resolve_compiler_version(
    compiler: str,
    *,
    log_text: str | None = None,
    log_path: Path | None = None,
    allow_probe: bool = False,
    trusted_format_profile: dict | None = None,
) -> str | None:
    """Resolve compiler version in honesty-first order: log, probe, known profile."""

    version = compiler_version_from_log_text(log_text)
    if version is not None:
        return version
    version = compiler_version_from_log_file(log_path)
    if version is not None:
        return version
    if allow_probe:
        version = probe_compiler_version(compiler)
        if version is not None:
            return version
    if isinstance(trusted_format_profile, dict):
        candidate = trusted_format_profile.get("compiler_version")
        if isinstance(candidate, str):
            return _bounded_version(candidate[:120])
    return None


__all__ = [
    "compiler_version_from_log_file",
    "compiler_version_from_log_text",
    "compiler_version_from_probe_output",
    "probe_compiler_version",
    "resolve_compiler_version",
]
