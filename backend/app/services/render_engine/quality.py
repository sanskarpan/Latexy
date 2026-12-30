"""Bounded checks on exact PDF bytes, independent of source-based ATS scores.

These diagnostics cannot prove visual quality or an ATS vendor's reading order.
They run after preview publication and never fetch hyperlink destinations.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Annotated, Any, Literal

from celery.exceptions import SoftTimeLimitExceeded
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from ...utils.bounded_io import MAX_COMPILED_PDF_BYTES
from ...utils.process_watchdog import ProcessWatchdog
from . import pdf_structure_worker
from .tagged_pdf import TAGGING_FALLBACK_REASONS

CheckStatus = Literal["checked", "partial", "unavailable"]
AccessibilityTagged = Literal["yes", "no", "unknown"]
AccessibilityStructureTree = Literal["present", "missing", "unknown"]
PDFUAStatus = Literal["pass", "fail", "not_validated", "unavailable"]
AccessibilityValidator = Literal["verapdf", "none"]
AccessibilityTaggingStatus = Literal["not_requested", "applied", "fallback"]
AccessibilityValidatorFlavour = Literal["ua1", "ua2"]

ACCESSIBILITY_FAILURE_MESSAGES: dict[str, str] = {
    "pdf_unreadable": "The compiled PDF could not be inspected for accessibility metadata.",
    "inspection_unavailable": "PDF accessibility inspection tools were unavailable during review.",
    "structure_unparseable": "The PDF catalog could not be parsed for tagging metadata.",
    "untagged_pdf": "The PDF catalog does not declare tagged structure.",
    "verapdf_unavailable": "The PDF/UA validator could not be executed or returned no result.",
    "verapdf_timeout": "PDF/UA validation exceeded the review deadline.",
    "verapdf_failed": "PDF/UA validation reported failures.",
    "report_missing": "No accessibility report was persisted for this compilation.",
    "report_invalid": "The persisted accessibility report was invalid.",
}

# Document /Lang is untrusted text. Only a bounded BCP 47 primary language plus
# an optional ISO region is retained; scripts/variants/extensions/private-use
# subtags are dropped rather than echoed back into admin analytics.
_PRIMARY_LANGUAGES = frozenset({
    "aa", "ab", "ae", "af", "ak", "am", "an", "ar", "as", "av", "ay", "az",
    "ba", "be", "bg", "bh", "bi", "bm", "bn", "bo", "br", "bs", "ca", "ce",
    "ch", "co", "cr", "cs", "cu", "cv", "cy", "da", "de", "dv", "dz", "ee",
    "el", "en", "eo", "es", "et", "eu", "fa", "ff", "fi", "fj", "fo", "fr",
    "fy", "ga", "gd", "gl", "gn", "gu", "gv", "ha", "he", "hi", "ho", "hr",
    "ht", "hu", "hy", "hz", "ia", "id", "ie", "ig", "ii", "ik", "io", "is",
    "it", "iu", "ja", "jv", "ka", "kg", "ki", "kj", "kk", "kl", "km", "kn",
    "ko", "kr", "ks", "ku", "kv", "kw", "ky", "la", "lb", "lg", "li", "ln",
    "lo", "lt", "lu", "lv", "mg", "mh", "mi", "mk", "ml", "mn", "mr", "ms",
    "mt", "my", "na", "nb", "nd", "ne", "ng", "nl", "nn", "no", "nr", "nv",
    "ny", "oc", "oj", "om", "or", "os", "pa", "pi", "pl", "ps", "pt", "qu",
    "rm", "rn", "ro", "ru", "rw", "sa", "sc", "sd", "se", "sg", "si", "sk",
    "sl", "sm", "sn", "so", "sq", "sr", "ss", "st", "su", "sv", "sw", "ta",
    "te", "tg", "th", "ti", "tk", "tl", "tn", "to", "tr", "ts", "tt", "tw",
    "ty", "ug", "uk", "ur", "uz", "ve", "vi", "vo", "wa", "wo", "xh", "yi",
    "yo", "za", "zh", "zu",
    # Common ISO 639-2/3 primaries used by resume /Lang tags.
    "ast", "ceb", "cmn", "fil", "fur", "gsw", "hak", "haw", "hbs", "lij",
    "nan", "nap", "nds", "sco", "scn", "vec", "wuu", "yue",
})
_REGIONS = frozenset({
    "AD", "AE", "AF", "AG", "AI", "AL", "AM", "AO", "AQ", "AR", "AS", "AT",
    "AU", "AW", "AX", "AZ", "BA", "BB", "BD", "BE", "BF", "BG", "BH", "BI",
    "BJ", "BL", "BM", "BN", "BO", "BQ", "BR", "BS", "BT", "BV", "BW", "BY",
    "BZ", "CA", "CC", "CD", "CF", "CG", "CH", "CI", "CK", "CL", "CM", "CN",
    "CO", "CR", "CU", "CV", "CW", "CX", "CY", "CZ", "DE", "DJ", "DK", "DM",
    "DO", "DZ", "EC", "EE", "EG", "EH", "ER", "ES", "ET", "FI", "FJ", "FK",
    "FM", "FO", "FR", "GA", "GB", "GD", "GE", "GF", "GG", "GH", "GI", "GL",
    "GM", "GN", "GP", "GQ", "GR", "GS", "GT", "GU", "GW", "GY", "HK", "HM",
    "HN", "HR", "HT", "HU", "ID", "IE", "IL", "IM", "IN", "IO", "IQ", "IR",
    "IS", "IT", "JE", "JM", "JO", "JP", "KE", "KG", "KH", "KI", "KM", "KN",
    "KP", "KR", "KW", "KY", "KZ", "LA", "LB", "LC", "LI", "LK", "LR", "LS",
    "LT", "LU", "LV", "LY", "MA", "MC", "MD", "ME", "MF", "MG", "MH", "MK",
    "ML", "MM", "MN", "MO", "MP", "MQ", "MR", "MS", "MT", "MU", "MV", "MW",
    "MX", "MY", "MZ", "NA", "NC", "NE", "NF", "NG", "NI", "NL", "NO", "NP",
    "NR", "NU", "NZ", "OM", "PA", "PE", "PF", "PG", "PH", "PK", "PL", "PM",
    "PN", "PR", "PS", "PT", "PW", "PY", "QA", "RE", "RO", "RS", "RU", "RW",
    "SA", "SB", "SC", "SD", "SE", "SG", "SH", "SI", "SJ", "SK", "SL", "SM",
    "SN", "SO", "SR", "SS", "ST", "SV", "SX", "SY", "SZ", "TC", "TD", "TF",
    "TG", "TH", "TJ", "TK", "TL", "TM", "TN", "TO", "TR", "TT", "TV", "TW",
    "TZ", "UA", "UG", "UM", "US", "UY", "UZ", "VA", "VC", "VE", "VG", "VI",
    "VN", "VU", "WF", "WS", "YE", "YT", "ZA", "ZM", "ZW",
})
_COMPILER_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_LANGUAGE_PRIMARY_RE = re.compile(r"^[A-Za-z]{2,3}$")
_LANGUAGE_REGION_ALPHA_RE = re.compile(r"^[A-Za-z]{2}$")
_LANGUAGE_REGION_NUMERIC_RE = re.compile(r"^[0-9]{3}$")


def normalize_language_tag(value: Any) -> str | None:
    """Return ``primary[-REGION]`` for an allowlisted BCP 47 tag, else None."""

    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 35 or any(ord(char) < 32 for char in text):
        return None
    parts = text.split("-")
    if not 1 <= len(parts) <= 2:
        return None
    primary = parts[0]
    if not _LANGUAGE_PRIMARY_RE.fullmatch(primary):
        return None
    primary = primary.lower()
    if primary not in _PRIMARY_LANGUAGES:
        return None
    if len(parts) == 1:
        return primary
    region = parts[1]
    if _LANGUAGE_REGION_NUMERIC_RE.fullmatch(region):
        return f"{primary}-{region}"
    if not _LANGUAGE_REGION_ALPHA_RE.fullmatch(region):
        return None
    region = region.upper()
    if region not in _REGIONS:
        return None
    return f"{primary}-{region}"


def valid_language_tag(value: Any) -> bool:
    """Return True only for a normalized, allowlisted language tag."""

    return normalize_language_tag(value) is not None


class PDFAccessibilityReport(BaseModel):
    """Observed PDF tagging/accessibility metadata, never a compliance claim.

    ``unknown`` and ``unavailable`` are explicit: inspection that cannot prove
    either a tagged or untagged structure must not report ``no`` or ``fail``.
    A PDF/UA ``pass``/``fail`` result requires persisted veraPDF evidence.
    """

    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1] = 1
    tagged: AccessibilityTagged = "unknown"
    structure_tree: AccessibilityStructureTree = "unknown"
    pdfua_status: PDFUAStatus = "unavailable"
    validator: AccessibilityValidator = "none"
    validator_version: str | None = Field(default=None, max_length=80)
    language: str | None = Field(default=None, max_length=35)
    failure_reason: str | None = Field(default=None, max_length=64)
    tagging_status: AccessibilityTaggingStatus = "not_requested"
    tagging_fallback_reason: str | None = Field(default=None, max_length=64)
    validator_flavour: AccessibilityValidatorFlavour | None = None
    compiler: str = Field(default="unknown", pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    compiler_version: str | None = Field(default=None, max_length=200)
    engine_fingerprint: str | None = Field(default=None, max_length=500)

    @field_validator("tagging_fallback_reason")
    @classmethod
    def known_tagging_fallback_reason(cls, value: str | None) -> str | None:
        if value is not None and value not in TAGGING_FALLBACK_REASONS:
            raise ValueError("Unknown tagged PDF fallback reason")
        return value

    @field_validator("language")
    @classmethod
    def known_language(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = normalize_language_tag(value)
        if normalized is None:
            raise ValueError("language must be a normalized BCP 47 primary/region tag")
        return normalized

    @field_validator("failure_reason")
    @classmethod
    def known_failure_reason(cls, value: str | None) -> str | None:
        if value is not None and value not in ACCESSIBILITY_FAILURE_MESSAGES:
            raise ValueError("Unknown PDF accessibility failure reason")
        return value

    @field_validator("validator_version", "compiler_version", "engine_fingerprint")
    @classmethod
    def safe_identity_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip() or any(ord(char) < 32 for char in value):
            raise ValueError("Accessibility identity text is invalid")
        return value

    @model_validator(mode="after")
    def validator_evidence_required(self) -> "PDFAccessibilityReport":
        if self.pdfua_status in ("pass", "fail") and self.validator != "verapdf":
            raise ValueError("PDF/UA results require veraPDF validator evidence")
        if self.tagging_status == "applied":
            if self.tagged != "yes" or self.structure_tree != "present":
                raise ValueError("Tagged PDF applied status requires tagged yes and structure tree present")
            if self.tagging_fallback_reason is not None:
                raise ValueError("Tagged PDF applied status cannot carry a fallback reason")
        elif self.tagging_status == "fallback":
            if self.tagging_fallback_reason is None:
                raise ValueError("Tagged PDF fallback status requires a fallback reason")
        elif self.tagging_fallback_reason is not None:
            raise ValueError("Tagged PDF not_requested status cannot carry a fallback reason")
        if self.validator_flavour is not None and self.validator != "verapdf":
            raise ValueError("validator_flavour requires veraPDF validator evidence")
        return self


class PDFChecks(BaseModel):
    """Observed diagnostics have narrower scope than visual/ATS certification."""
    model_config = ConfigDict(extra="forbid", strict=True)
    page_count: CheckStatus = "unavailable"
    bounds: CheckStatus = "unavailable"
    text_size: CheckStatus = "unavailable"
    field_presence: CheckStatus = "unavailable"
    font_embedding: CheckStatus = "unavailable"
    links: CheckStatus = "unavailable"
    extraction_order: CheckStatus = "unavailable"
    line_spacing: CheckStatus = "unavailable"


class PDFQualityReport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1] = 1
    status: Literal["checked", "unavailable"]
    pdf_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    page_count: StrictInt | None = Field(default=None, ge=1, le=1000)
    word_count: StrictInt = Field(default=0, ge=0, le=100000)
    missing_field_count: StrictInt = Field(default=0, ge=0, le=400)
    embedded_font_count: StrictInt = Field(default=0, ge=0, le=10000)
    link_count: StrictInt = Field(default=0, ge=0, le=10000)
    checks: PDFChecks = Field(default_factory=PDFChecks)
    accessibility: PDFAccessibilityReport = Field(default_factory=PDFAccessibilityReport)
    warnings: list[Annotated[str, Field(max_length=240)]] = Field(max_length=10)

    @field_validator("warnings")
    @classmethod
    def known_warnings(cls, values):
        if any(value not in MESSAGES.values() for value in values):
            raise ValueError("Unknown PDF review diagnostic")
        return values


MESSAGES = {
    "page_count": "The PDF exceeds two pages. Review its length before accepting changes.",
    "off_page": "Some extracted text extends beyond the page. Check the PDF for clipped content.",
    "small_text": "Some extracted text is unusually small. Check readability in the PDF.",
    "missing_fields": "Some resume fields could not be found exactly in extracted PDF text. Check that they remain readable.",
    "unembedded_fonts": "Some PDF fonts are not embedded. Appearance may vary between viewers.",
    "missing_links": "Some source hyperlinks are missing from PDF annotations. Check your contact links.",
    "extraction_order": "Extracted PDF fields differ from their source order. Check how the PDF reads when copied as text.",
    "line_overlap": "Some extracted text lines overlap vertically. Check line spacing in the PDF.",
    "unavailable": "PDF layout checks were unavailable. Review the displayed PDF before accepting changes.",
}


def inspect_boxes(xml: bytes, document: dict) -> dict:
    """Report observed boxes without guessing fields or certifying reading order."""
    if len(xml) > 16 * 1024 * 1024:
        raise ValueError("PDF text exceeds the review limit")
    root = ET.fromstring(xml)
    pages = root.findall(".//{*}page")
    if not 1 <= len(pages) <= 1000:
        raise ValueError("Invalid PDF page count")
    words, issues = [], []
    checks = PDFChecks(page_count="checked", bounds="checked", text_size="partial", field_presence="partial")
    observed_line_pairs = 0
    if len(pages) > 2:
        issues.append("page_count")
    for page in pages:
        width, height = float(page.attrib["width"]), float(page.attrib["height"])
        if not all(math.isfinite(n) and 0 < n <= 20000 for n in (width, height)):
            raise ValueError("Invalid PDF page size")
        for word in page.findall(".//{*}word"):
            x, y, x2, y2 = (float(word.attrib[key]) for key in ("xMin", "yMin", "xMax", "yMax"))
            if not all(math.isfinite(n) for n in (x, y, x2, y2)) or x2 <= x or y2 <= y:
                raise ValueError("Invalid PDF text box")
            if x < -1 or y < -1 or x2 > width + 1 or y2 > height + 1:
                issues.append("off_page")
            # Bounding-box height is a diagnostic, not the nominal font size.
            if y2 - y < 4:
                issues.append("small_text")
            words.extend(unicodedata.normalize("NFKC", "".join(word.itertext())).split())
            if len(words) > 100000:
                raise ValueError("PDF word budget exceeded")
        # Only independent lines within the same extracted block are compared.
        # Other blocks may intentionally sit side by side or contain decorations.
        for block in page.findall(".//{*}block"):
            line_bounds = []
            for line in block.findall("{*}line"):
                boxes = line.findall("{*}word")
                if boxes:
                    line_bounds.append((min(float(w.attrib["yMin"]) for w in boxes),
                                        max(float(w.attrib["yMax"]) for w in boxes)))
            for before, after in zip(line_bounds, line_bounds[1:]):
                observed_line_pairs += 1
                if before[0] <= after[0] < before[1] - 1:
                    issues.append("line_overlap")
    if observed_line_pairs:
        checks.line_spacing = "partial"  # glyph bounds do not prove nominal spacing/readability
    if not words:
        raise ValueError("PDF text extraction is empty")
    text = " " + " ".join(words) + " "
    nodes = document.get("nodes", [])
    if not isinstance(nodes, list) or len(nodes) > 400:
        raise ValueError("PDF field budget exceeded")
    missing = 0
    ordered_fields = []
    for node in nodes:
        span = node.get("source_span")
        if document.get("source_mode") == "managed" and not isinstance(span, dict):
            # Hidden sections and ambiguous source mappings are not known to be
            # rendered; absence must not masquerade as a lost visible field.
            continue
        field = " ".join(unicodedata.normalize("NFKC", node.get("text", "")).split())
        if len(field) > 4000:
            raise ValueError("PDF field exceeds limit")
        # Template punctuation can sit immediately after a field (degree,
        # company, etc.). Preserve symbol-bearing skills such as C++ while
        # accepting ordinary punctuation delimiters around the exact text.
        if field:
            matches = list(re.finditer(r"(?:^|[\s,;.:()!?])" + re.escape(field) + r"(?=$|[\s,;.:()!?])", text))
            if not matches:
                missing += 1
            if (len(matches) == 1 and document.get("source_mode") == "managed" and isinstance(span, dict)
                    and type(span.get("start")) is int and type(span.get("end")) is int
                    and 0 <= span["start"] < span["end"]):
                ordered_fields.append((span["start"], span["end"], matches[0].start()))
    # Check only unique, non-overlapping managed fields. This compares literal
    # extraction against deterministic source order, not an ATS vendor's order,
    # script-direction correctness, or a reconstructed arbitrary-PDF structure.
    candidates = sorted(ordered_fields)
    unambiguous = [field for index, field in enumerate(candidates)
                   if (index == 0 or candidates[index - 1][1] <= field[0])
                   and (index + 1 == len(candidates) or field[1] <= candidates[index + 1][0])]
    if len(unambiguous) >= 2:
        checks.extraction_order = "partial"
        if any(before[2] > after[2] for before, after in zip(unambiguous, unambiguous[1:])):
            issues.append("extraction_order")
    if missing:
        issues.append("missing_fields")
    return {"page_count": len(pages), "word_count": len(words), "missing_field_count": missing,
            "checks": checks.model_dump(), "warnings": [MESSAGES[key] for key in dict.fromkeys(issues)]}


# --------------------------------------------------------------------------- #
#  Bounded PDF accessibility/tagging inspection                              #
# --------------------------------------------------------------------------- #

_PDF_PARSE_SECONDS = 3.0
_PDF_STRUCTURE_STARTUP_GRACE_SECONDS = 0.5
_PDF_STRUCTURE_OUTPUT_LIMIT_BYTES = 16 * 1024
_PDF_STRUCTURE_MEMORY_LIMIT_BYTES = 512 * 1024 * 1024
_PDF_STRUCTURE_TIMEOUT_ENV = "LATEXY_PDF_STRUCTURE_TIMEOUT"
_PDF_STRUCTURE_MEMORY_ENV = "LATEXY_PDF_STRUCTURE_MEMORY_BYTES"
_PDF_STRUCTURE_MAX_INPUT_ENV = "LATEXY_PDF_STRUCTURE_MAX_INPUT_BYTES"
_VERAPDF_TIMEOUT_SECONDS = 20.0
_VERAPDF_VERSION_BUDGET_SECONDS = 3.0
_VERAPDF_VERSION_PATTERN = re.compile(
    r"(?i)\bveraPDF\s+v?([0-9]+(?:\.[0-9]+){0,3}(?:[-+][A-Za-z0-9.]+)?)"
)
_VERAPDF_BARE_VERSION_PATTERN = re.compile(
    r"(?im)^\s*v?([0-9]+(?:\.[0-9]+){1,3}(?:[-+][A-Za-z0-9.]+)?)\s*$"
)


def _pdf_structure_environment(timeout: float) -> dict[str, str]:
    """Build a minimal child environment without worker secrets or loader hooks."""

    environment: dict[str, str] = {}
    for key in ("PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "windir"):
        value = os.environ.get(key)
        if isinstance(value, str) and value:
            environment[key] = value
    if os.name == "posix":
        for key in ("LANG", "LC_ALL", "LC_CTYPE"):
            value = os.environ.get(key)
            if isinstance(value, str) and value:
                environment[key] = value
        environment.setdefault("PATH", "/usr/bin:/bin")
    environment[_PDF_STRUCTURE_TIMEOUT_ENV] = f"{timeout:.6f}"
    environment[_PDF_STRUCTURE_MEMORY_ENV] = str(_PDF_STRUCTURE_MEMORY_LIMIT_BYTES)
    environment[_PDF_STRUCTURE_MAX_INPUT_ENV] = str(MAX_COMPILED_PDF_BYTES)
    return environment


def _kill_pdf_structure_worker(process: subprocess.Popen[Any]) -> None:
    """Kill the parser and its POSIX process group; fall back to kill()."""

    pid = getattr(process, "pid", None)
    if os.name == "posix" and isinstance(pid, int):
        try:
            os.killpg(pid, signal.SIGKILL)
        except (OSError, ProcessLookupError, PermissionError):
            pass
    try:
        if process.poll() is None:
            process.kill()
    except (OSError, ProcessLookupError, AttributeError, ValueError):
        pass


def _reap_pdf_structure_worker(process: subprocess.Popen[Any]) -> None:
    """Reap a parser child with bounded waits so no zombie survives."""

    try:
        process.wait(timeout=2.0)
        return
    except subprocess.TimeoutExpired:
        _kill_pdf_structure_worker(process)
    except (OSError, ValueError, AttributeError, AssertionError):
        return
    try:
        process.wait(timeout=1.0)
    except (subprocess.TimeoutExpired, OSError, ValueError, AttributeError):
        pass


def _spawn_pdf_structure_worker(timeout: float) -> subprocess.Popen[Any] | None:
    """Start the standalone parser script directly with no shell or temp file."""

    script = getattr(pdf_structure_worker, "__file__", None)
    if not isinstance(script, str) or not script:
        return None
    options: dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "shell": False,
        "env": _pdf_structure_environment(timeout),
        "close_fds": True,
    }
    if os.name == "posix":
        options["start_new_session"] = True
    else:
        options["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        return subprocess.Popen([sys.executable, "-I", script], **options)
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        return None


def _drain_pdf_structure_stderr(stream: Any) -> None:
    try:
        while True:
            chunk = stream.read(65536)
            if not isinstance(chunk, (bytes, bytearray)) or not chunk:
                break
    except (OSError, ValueError, AttributeError):
        pass


def _close_pdf_structure_streams(process: subprocess.Popen[Any]) -> None:
    for attribute in ("stdin", "stdout", "stderr"):
        stream = getattr(process, attribute, None)
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def _run_pdf_structure_worker(pdf: bytes, timeout: float) -> bytes | None:
    """Run pdfminer in a short-lived isolated subprocess with a hard deadline.

    The child is ``python -I`` executing the standalone worker module directly;
    no shell, process-context spawn or inherited worker environment is used.
    The PDF travels over stdin, stdout JSON is capped, stderr is drained without
    retention, and the child process group is killed and reaped on timeout,
    output overflow, crash or watchdog failure.
    """

    if not isinstance(pdf, (bytes, bytearray)) or len(pdf) > MAX_COMPILED_PDF_BYTES:
        return None
    deadline = time.monotonic() + timeout + _PDF_STRUCTURE_STARTUP_GRACE_SECONDS
    try:
        process = _spawn_pdf_structure_worker(timeout)
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        return None
    if process is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        _kill_pdf_structure_worker(process)
        _reap_pdf_structure_worker(process)
        _close_pdf_structure_streams(process)
        return None
    watchdog: ProcessWatchdog | None = None
    monitoring = False
    clean_exit = False
    stderr_thread: threading.Thread | None = None
    try:
        poll_interval = min(0.25, max(0.01, remaining / 2))
        watchdog = ProcessWatchdog(
            process,
            timeout=remaining,
            is_cancelled=lambda: False,
            poll_interval=poll_interval,
            terminate=_kill_pdf_structure_worker,
        )
        watchdog.start()
        monitoring = True
        stdin = getattr(process, "stdin", None)
        stdout = getattr(process, "stdout", None)
        stderr = getattr(process, "stderr", None)
        if stderr is not None:
            stderr_thread = threading.Thread(
                target=_drain_pdf_structure_stderr,
                args=(stderr,),
                name="latexy-pdf-structure-stderr",
                daemon=True,
            )
            stderr_thread.start()
        if stdin is not None:
            try:
                stdin.write(bytes(pdf))
                stdin.flush()
            except (OSError, ValueError, BrokenPipeError):
                pass
            finally:
                try:
                    stdin.close()
                except (OSError, ValueError):
                    pass
        raw: bytes | None = None
        if watchdog.reason is None and stdout is not None:
            try:
                raw = stdout.read(_PDF_STRUCTURE_OUTPUT_LIMIT_BYTES + 1)
            except (OSError, ValueError, AttributeError):
                raw = None
        if watchdog.reason is not None:
            return None
        if not raw or len(raw) > _PDF_STRUCTURE_OUTPUT_LIMIT_BYTES:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            exitcode = process.wait(timeout=remaining)
        except (subprocess.TimeoutExpired, OSError, ValueError, AttributeError):
            return None
        if watchdog.reason is not None or exitcode != 0:
            return None
        clean_exit = True
        return raw
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        return None
    finally:
        if watchdog is not None and monitoring:
            watchdog.stop()
        try:
            alive = process.poll() is None
        except (AttributeError, OSError, ValueError):
            alive = True
        if alive or not clean_exit:
            # Also clean up descendants even if the group leader exited first.
            _kill_pdf_structure_worker(process)
        _reap_pdf_structure_worker(process)
        if stderr_thread is not None:
            stderr_thread.join(timeout=0.5)
        _close_pdf_structure_streams(process)


def inspect_pdf_structure(pdf: bytes, *, timeout: float | None = None) -> dict:
    """Inspect only the latest PDF Catalog for tagging markers in a child.

    Parsing is isolated from the caller's process and bounded by a hard
    wall-clock deadline, memory limit on POSIX and decompression/token/object
    budgets inside the child. Missing, damaged, encrypted, timed-out or
    oversized input returns ``unknown``; absence of a marker is reported only
    when the latest Catalog parsed.
    """

    result = {"parsed": False, "tagged": "unknown", "structure_tree": "unknown", "language": None}
    if (
        not isinstance(pdf, (bytes, bytearray))
        or not pdf.startswith(b"%PDF-")
        or len(pdf) > MAX_COMPILED_PDF_BYTES
    ):
        return result
    seconds = _PDF_PARSE_SECONDS if timeout is None else timeout
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return result
    if not math.isfinite(seconds) or seconds <= 0:
        return result
    try:
        raw = _run_pdf_structure_worker(bytes(pdf), min(seconds, 10.0))
        if not raw:
            return result
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("parsed") is not True:
            return result
        tagged = payload.get("tagged")
        structure_tree = payload.get("structure_tree")
        language = payload.get("language")
        if tagged not in ("yes", "no", "unknown") or structure_tree not in (
            "present",
            "missing",
            "unknown",
        ):
            return result
        if language is not None and not isinstance(language, str):
            language = None
        return {
            "parsed": True,
            "tagged": tagged,
            "structure_tree": structure_tree,
            "language": normalize_language_tag(language),
        }
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        # Any parser/spawn/watchdog failure degrades conservatively to unknown.
        return result


def _normalize_compiler(value: Any) -> str:
    if isinstance(value, str):
        normalized = value.strip().lower()
        if _COMPILER_PATTERN.fullmatch(normalized):
            return normalized
    return "unknown"


def _bounded_identity_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > limit or any(ord(char) < 32 for char in text):
        return None
    return text


def _kill_process_group(process: subprocess.Popen) -> None:
    """Terminate the child plus descendants (JVM launchers can keep pipes open)."""

    pid = getattr(process, "pid", None)
    if os.name == "posix" and isinstance(pid, int):
        try:
            os.killpg(pid, signal.SIGKILL)
        except (OSError, ProcessLookupError, PermissionError):
            pass
    try:
        if process.poll() is None:
            process.kill()
    except (OSError, ProcessLookupError, AttributeError):
        pass


def _run_bounded_command(arguments: list[str], deadline: float, limit: int) -> tuple[int, bytes]:
    """Run one bounded child in its own process group and enforce the deadline."""

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("PDF review deadline reached")
    popen_options: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "posix":
        popen_options["start_new_session"] = True
    else:
        popen_options["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    process = subprocess.Popen(arguments, **popen_options)
    poll_interval = min(0.25, max(0.01, remaining / 2))
    watchdog = ProcessWatchdog(
        process,
        timeout=remaining,
        is_cancelled=lambda: False,
        poll_interval=poll_interval,
        terminate=_kill_process_group,
    )
    monitoring = False
    output = bytearray()
    clean_exit = False
    try:
        watchdog.start()
        monitoring = True
        while True:
            chunk = process.stdout.read(65536)
            if not chunk:
                break
            if len(output) + len(chunk) > limit:
                raise ValueError("PDF inspection output exceeds limit")
            output.extend(chunk)
            if watchdog.reason:
                break
        process.wait()
        if watchdog.reason == "timeout":
            raise TimeoutError("PDF inspection exceeded deadline")
        if watchdog.reason == "cancelled":
            raise RuntimeError("PDF inspection cancelled")
        if watchdog.reason:
            raise ValueError("PDF inspection failed")
        clean_exit = True
        return (process.returncode if process.returncode is not None else -1), bytes(output)
    finally:
        if monitoring:
            watchdog.stop()
        if process.poll() is None:
            _kill_process_group(process)
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                process.wait()
        elif not clean_exit:
            _kill_process_group(process)
        try:
            process.stdout.close()
        except OSError:
            pass


def _parse_verapdf_version(output: bytes) -> str | None:
    text = output.decode("utf-8", "replace")[:8192]
    match = _VERAPDF_VERSION_PATTERN.search(text)
    if match:
        return match.group(1)[:80]
    match = _VERAPDF_BARE_VERSION_PATTERN.search(text)
    if match:
        return match.group(1)[:80]
    return None


def _verapdf_version(executable: str, deadline: float) -> str | None:
    now = time.monotonic()
    probe_deadline = min(deadline, now + _VERAPDF_VERSION_BUDGET_SECONDS)
    if probe_deadline <= now:
        return None
    try:
        returncode, output = _run_bounded_command(
            [executable, "--version"], probe_deadline, 64 * 1024
        )
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        return None
    if returncode != 0:
        return None
    return _parse_verapdf_version(output)


def _verapdf_result(
    pdf: bytes,
    *,
    path: Path | None,
    deadline: float | None,
    flavour: AccessibilityValidatorFlavour = "ua1",
) -> dict[str, Any]:
    """Run veraPDF only when present; never infer a pass without evidence."""

    if flavour not in ("ua1", "ua2"):
        flavour = "ua1"
    executable = shutil.which("verapdf")
    if not executable:
        return {
            "pdfua_status": "not_validated",
            "validator": "none",
            "validator_version": None,
            "validator_flavour": None,
            "failure_reason": None,
        }
    if deadline is None:
        deadline = time.monotonic() + _VERAPDF_TIMEOUT_SECONDS
    version = _verapdf_version(executable, deadline)

    def run(target: Path) -> tuple[int, bytes]:
        return _run_bounded_command(
            [executable, "--format", "text", "--flavour", flavour, str(target)],
            deadline,
            512 * 1024,
        )

    try:
        if path is not None:
            returncode, output = run(path)
        else:
            with tempfile.TemporaryDirectory(prefix="latexy-pdfua-") as directory:
                target = Path(directory) / "document.pdf"
                # TemporaryDirectory is private (0700); isolated transient file only.
                target.write_bytes(pdf)
                returncode, output = run(target)
    except TimeoutError:
        return {
            "pdfua_status": "unavailable",
            "validator": "verapdf",
            "validator_version": version,
            "validator_flavour": flavour,
            "failure_reason": "verapdf_timeout",
        }
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return {
            "pdfua_status": "unavailable",
            "validator": "verapdf",
            "validator_version": version,
            "validator_flavour": flavour,
            "failure_reason": "verapdf_unavailable",
        }
    text = output.decode("utf-8", "replace")
    if version is None:
        match = _VERAPDF_VERSION_PATTERN.search(text[:4096])
        if match:
            version = match.group(1)[:80]
    has_pass = re.search(r"(?i)\bPASS\b", text) is not None
    has_fail = re.search(r"(?i)\bFAIL\b", text) is not None
    identity = {"validator": "verapdf", "validator_version": version, "validator_flavour": flavour}
    if returncode == 0 and has_pass and not has_fail:
        return {**identity, "pdfua_status": "pass", "failure_reason": None}
    if returncode in (0, 1) and has_fail:
        return {**identity, "pdfua_status": "fail", "failure_reason": "verapdf_failed"}
    return {**identity, "pdfua_status": "unavailable", "failure_reason": "verapdf_unavailable"}


def _finalize_accessibility_report(report: dict[str, Any]) -> dict:
    """Validate a report while failing closed on tagging claims.

    An ``applied`` claim without observed ``tagged=yes`` and
    ``structure_tree=present`` becomes a ``fallback`` with ``untagged_output``.
    A ``fallback`` always carries an allowlisted reason. A validator flavour is
    retained only when veraPDF actually produced validator evidence.
    """

    data = dict(report)
    status = data.get("tagging_status", "not_requested")
    if status not in ("not_requested", "applied", "fallback"):
        status = "not_requested"
    reason = data.get("tagging_fallback_reason")
    if reason not in TAGGING_FALLBACK_REASONS:
        reason = None
    if status == "applied":
        if data.get("tagged") == "yes" and data.get("structure_tree") == "present" and reason is None:
            reason = None
        else:
            status = "fallback"
            reason = reason or "untagged_output"
    elif status == "fallback":
        reason = reason or "verification_failed"
    else:
        reason = None
    data["tagging_status"] = status
    data["tagging_fallback_reason"] = reason
    if data.get("validator_flavour") not in ("ua1", "ua2") or data.get("validator") != "verapdf":
        data["validator_flavour"] = None
    return PDFAccessibilityReport.model_validate(data).model_dump()


def inspect_pdf_accessibility(
    pdf: bytes | None,
    *,
    compiler: str = "unknown",
    compiler_version: str | None = None,
    engine_fingerprint: str | None = None,
    deadline: float | None = None,
    path: Path | None = None,
    check_validator: bool = True,
    unavailable_reason: str | None = None,
    flavour: AccessibilityValidatorFlavour = "ua1",
    tagging_status: AccessibilityTaggingStatus = "not_requested",
    tagging_fallback_reason: str | None = None,
) -> dict:
    """Return the bounded accessibility metadata report for exact PDF bytes."""

    if flavour not in ("ua1", "ua2"):
        flavour = "ua1"
    if tagging_status not in ("not_requested", "applied", "fallback"):
        tagging_status = "not_requested"
    report = PDFAccessibilityReport(
        compiler=_normalize_compiler(compiler),
        compiler_version=_bounded_identity_text(compiler_version, 200),
        engine_fingerprint=_bounded_identity_text(engine_fingerprint, 500),
    ).model_dump()
    report.update(
        tagging_status=tagging_status,
        tagging_fallback_reason=tagging_fallback_reason,
        validator_flavour=None,
    )
    if not pdf or len(pdf) > MAX_COMPILED_PDF_BYTES or not pdf.startswith(b"%PDF-"):
        report.update(
            tagged="unknown",
            structure_tree="unknown",
            language=None,
            pdfua_status="unavailable",
            validator="none",
            validator_version=None,
            failure_reason="pdf_unreadable",
        )
        return _finalize_accessibility_report(report)
    try:
        structure = inspect_pdf_structure(pdf)
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        structure = {
            "parsed": False,
            "tagged": "unknown",
            "structure_tree": "unknown",
            "language": None,
        }
    if not structure["parsed"]:
        report.update(
            tagged="unknown",
            structure_tree="unknown",
            language=None,
            pdfua_status="unavailable",
            validator="none",
            validator_version=None,
            failure_reason="structure_unparseable",
        )
        return _finalize_accessibility_report(report)
    report.update(
        tagged=structure["tagged"],
        structure_tree=structure["structure_tree"],
        language=structure["language"],
    )
    if not check_validator:
        report.update(
            pdfua_status="unavailable" if unavailable_reason else "not_validated",
            validator="none",
            validator_version=None,
            failure_reason=(
                unavailable_reason
                if unavailable_reason
                else ("untagged_pdf" if structure["tagged"] == "no" else None)
            ),
        )
        return _finalize_accessibility_report(report)
    validator = _verapdf_result(pdf, path=path, deadline=deadline, flavour=flavour)
    report.update(validator)
    if report["pdfua_status"] == "pass":
        report["failure_reason"] = None
    elif report["failure_reason"] is None and structure["tagged"] == "no":
        report["failure_reason"] = "untagged_pdf"
    return _finalize_accessibility_report(report)


def review_pdf(
    pdf: bytes | None,
    document: dict,
    source: str,
    *,
    timeout: float = 6,
    compiler: str = "pdflatex",
    compiler_version: str | None = None,
    engine_fingerprint: str | None = None,
    flavour: AccessibilityValidatorFlavour = "ua1",
    tagging_status: AccessibilityTaggingStatus = "not_requested",
    tagging_fallback_reason: str | None = None,
) -> dict:
    """A shared deadline bounds all Poppler calls; failed checks stay explicit."""
    identity = {
        "pdf_sha256": hashlib.sha256(pdf or b"").hexdigest(),
        "source_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
    }
    accessibility_identity = {
        "compiler": compiler,
        "compiler_version": compiler_version,
        "engine_fingerprint": engine_fingerprint,
        "flavour": flavour,
        "tagging_status": tagging_status,
        "tagging_fallback_reason": tagging_fallback_reason,
    }
    def unavailable_report() -> dict:
        try:
            accessibility = inspect_pdf_accessibility(
                pdf,
                **accessibility_identity,
                check_validator=False,
                unavailable_reason="inspection_unavailable",
            )
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            try:
                base = PDFAccessibilityReport(
                    compiler=_normalize_compiler(compiler),
                    compiler_version=_bounded_identity_text(compiler_version, 200),
                    engine_fingerprint=_bounded_identity_text(engine_fingerprint, 500),
                    failure_reason="inspection_unavailable",
                ).model_dump()
                base.update(
                    tagged="unknown",
                    structure_tree="unknown",
                    tagging_status=tagging_status,
                    tagging_fallback_reason=tagging_fallback_reason,
                    validator_flavour=None,
                )
                accessibility = _finalize_accessibility_report(base)
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                accessibility = PDFAccessibilityReport().model_dump()
        return PDFQualityReport(
            status="unavailable",
            **identity,
            accessibility=accessibility,
            warnings=[MESSAGES["unavailable"]],
        ).model_dump()

    if (not pdf or len(pdf) > MAX_COMPILED_PDF_BYTES or not pdf.startswith(b"%PDF-")
            or document.get("source_sha256") != identity["source_sha256"]
            or not all(shutil.which(tool) for tool in ("pdftotext", "pdffonts", "pdfinfo"))):
        return unavailable_report()
    deadline = time.monotonic() + min(max(timeout, .1), 10)
    try:
        with tempfile.TemporaryDirectory(prefix="latexy-pdf-review-") as directory:
            root = Path(directory)
            path = root / "document.pdf"
            # TemporaryDirectory is private (0700); isolated transient file only.
            path.write_bytes(pdf)

            def run(arguments, limit):
                returncode, output = _run_bounded_command(arguments, deadline, limit)
                if returncode:
                    raise ValueError("PDF inspection failed")
                return output

            xml = run(["pdftotext", "-bbox-layout", "-enc", "UTF-8", str(path), "-"], 16 * 1024 * 1024)
            report = inspect_boxes(xml, document)
            fonts = run(["pdffonts", str(path)], 512 * 1024).decode("utf-8", "replace")
            entries = re.findall(r"\s+(yes|no)\s+(?:yes|no)\s+(?:yes|no)\s+\d+\s+\d+\s*$", fonts, re.M)
            if not entries or len(entries) > 10000:
                raise ValueError("PDF font inspection incomplete")
            report["embedded_font_count"] = entries.count("yes")
            report["checks"]["font_embedding"] = "checked"
            if "no" in entries:
                report["warnings"].append(MESSAGES["unembedded_fonts"])
            annotations = run(["pdfinfo", "-url", str(path)], 512 * 1024).decode("utf-8", "replace")
            links = set(re.findall(r"(?:https?://|mailto:)[^\s]+", annotations))
            if len(links) > 10000:
                raise ValueError("PDF link inspection exceeds limit")
            report["link_count"] = len(links)
            report["checks"]["links"] = "partial"  # literal source hrefs; no destination fetch or link health claim
            expected = set()
            for link in re.findall(r"\\href\{([^{}]{1,2048})\}", source):
                link = re.sub(r"\\([%_&#$])", r"\1", link)
                if re.match(r"(?:https?://|mailto:)", link) and not re.search(r"[\s\\]", link):
                    expected.add(link)
            if len(expected) > 64:
                raise ValueError("Source link review exceeds limit")
            if expected - links:
                report["warnings"].append(MESSAGES["missing_links"])
            # veraPDF gets its own bounded budget, independent of Poppler's
            # six-second review deadline.
            accessibility = inspect_pdf_accessibility(
                pdf,
                **accessibility_identity,
                path=path,
                check_validator=True,
            )
            return PDFQualityReport(
                status="checked",
                **identity,
                accessibility=accessibility,
                **report,
            ).model_dump()
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        # Diagnostics must never turn a successful compile into a failed one.
        return unavailable_report()
