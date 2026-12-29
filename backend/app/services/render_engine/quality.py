"""Bounded checks on exact PDF bytes, independent of source-based ATS scores.

These diagnostics cannot prove visual quality or an ATS vendor's reading order.
They run after preview publication and never fetch hyperlink destinations.
"""
from __future__ import annotations

import hashlib
import math
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from ...utils.bounded_io import MAX_COMPILED_PDF_BYTES
from ...utils.process_watchdog import ProcessWatchdog

CheckStatus = Literal["checked", "partial", "unavailable"]
AccessibilityTagged = Literal["yes", "no", "unknown"]
AccessibilityStructureTree = Literal["present", "missing", "unknown"]
PDFUAStatus = Literal["pass", "fail", "not_validated", "unavailable"]
AccessibilityValidator = Literal["verapdf", "none"]

ACCESSIBILITY_FAILURE_MESSAGES: dict[str, str] = {
    "pdf_unreadable": "The compiled PDF could not be inspected for accessibility metadata.",
    "inspection_unavailable": "PDF accessibility inspection tools were unavailable during review.",
    "structure_unparseable": "The PDF catalog could not be parsed for tagging metadata.",
    "untagged_pdf": "The PDF catalog does not declare tagged structure.",
    "verapdf_unavailable": "The PDF/UA validator could not be executed or returned no result.",
    "verapdf_timeout": "PDF/UA validation exceeded the review deadline.",
    "verapdf_failed": "PDF/UA validation reported failures.",
    "report_missing": "No accessibility report was persisted for this compilation.",
}

# Bounded BCP 47 language tag shape (primary language + optional subtags).
BCP47_PATTERN = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{1,8})*$")
_COMPILER_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def valid_language_tag(value: Any) -> bool:
    """Return True only for a bounded BCP 47-shaped language tag."""

    return (
        isinstance(value, str)
        and 0 < len(value) <= 35
        and BCP47_PATTERN.fullmatch(value) is not None
    )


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
    compiler: str = Field(default="unknown", pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    compiler_version: str | None = Field(default=None, max_length=200)
    engine_fingerprint: str | None = Field(default=None, max_length=500)

    @field_validator("language")
    @classmethod
    def known_language(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not valid_language_tag(value):
            raise ValueError("language must be a bounded BCP 47 tag")
        return value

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

_PDF_WS = b"\x00\t\n\x0c\r "
_PDF_DELIMITERS = b"()<>[]{}/%"
_PDF_REF_PATTERN = re.compile(rb"(\d{1,10})\s+(\d{1,5})\s+R(?![A-Za-z0-9])")
_VERAPDF_VERSION_PATTERN = re.compile(r"(?i)\bveraPDF\s+v?(\d+(?:\.\d+){0,3}(?:[-+][A-Za-z0-9.]+)?)")
_PDF_OBJECT_LIMIT = 65536


def _skip_pdf_space(data: bytes, index: int, end: int) -> int:
    while index < end:
        byte = data[index]
        if byte in _PDF_WS:
            index += 1
        elif byte == 0x25:  # % comment through end of line
            while index < end and data[index] not in (0x0A, 0x0D):
                index += 1
        else:
            break
    return index


def _read_pdf_name(data: bytes, index: int, end: int) -> tuple[str, int]:
    index += 1  # consume '/'
    start = index
    while index < end and index - start <= 64:
        byte = data[index]
        if byte in _PDF_WS or byte in _PDF_DELIMITERS:
            break
        index += 1
    if index == start or index - start > 64:
        raise ValueError("Invalid PDF name")
    return data[start:index].decode("latin-1"), index


def _read_pdf_literal_string(data: bytes, index: int, end: int) -> tuple[bytes, int]:
    index += 1  # consume '('
    output = bytearray()
    depth = 1
    escapes = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
    while index < end:
        byte = data[index]
        index += 1
        if byte == 0x5C:  # backslash
            if index >= end:
                raise ValueError("Unterminated PDF string escape")
            escaped = data[index]
            index += 1
            if escaped in escapes:
                output.append(escapes[escaped])
            elif escaped in (0x28, 0x29, 0x5C):
                output.append(escaped)
            elif 0x30 <= escaped <= 0x37:
                digits = bytes([escaped])
                while len(digits) < 3 and index < end and 0x30 <= data[index] <= 0x37:
                    digits += bytes([data[index]])
                    index += 1
                output.append(int(digits, 8) & 0xFF)
            elif escaped == 0x0D:
                if index < end and data[index] == 0x0A:
                    index += 1
            elif escaped != 0x0A:
                output.append(escaped)
        elif byte == 0x28:
            depth += 1
            output.append(byte)
        elif byte == 0x29:
            depth -= 1
            if depth == 0:
                return bytes(output), index
            output.append(byte)
        else:
            output.append(byte)
        if len(output) > 1024:
            raise ValueError("PDF string exceeds limit")
    raise ValueError("Unterminated PDF string")


def _read_pdf_hex_string(data: bytes, index: int, end: int) -> tuple[bytes, int]:
    index += 1  # consume '<'
    digits = bytearray()
    while index < end:
        byte = data[index]
        index += 1
        if byte == 0x3E:  # '>'
            if len(digits) % 2:
                digits.append(ord("0"))
            try:
                return bytes.fromhex(digits.decode("ascii")), index
            except ValueError as exc:
                raise ValueError("Invalid PDF hex string") from exc
        if byte in _PDF_WS:
            continue
        if not (0x30 <= byte <= 0x39 or 0x41 <= byte <= 0x46 or 0x61 <= byte <= 0x66):
            raise ValueError("Invalid PDF hex string digit")
        digits.append(byte)
        if len(digits) > 2048:
            raise ValueError("PDF string exceeds limit")
    raise ValueError("Unterminated PDF hex string")


def _parse_pdf_value(data: bytes, index: int, end: int, depth: int = 0) -> tuple[Any, int]:
    if depth > 8:
        raise ValueError("PDF dictionary nesting exceeded")
    index = _skip_pdf_space(data, index, end)
    if index >= end:
        raise ValueError("Unexpected end of PDF object")
    byte = data[index]
    if data.startswith(b"<<", index):
        index += 2
        result: dict[str, Any] = {}
        for _ in range(128):
            index = _skip_pdf_space(data, index, end)
            if data.startswith(b">>", index):
                return result, index + 2
            if index >= end or data[index] != 0x2F:
                raise ValueError("Invalid PDF dictionary key")
            key, index = _read_pdf_name(data, index, end)
            value, index = _parse_pdf_value(data, index, end, depth + 1)
            result[key] = value
        raise ValueError("PDF dictionary exceeds field limit")
    if byte == 0x5B:  # '['
        index += 1
        items: list[Any] = []
        for _ in range(64):
            index = _skip_pdf_space(data, index, end)
            if index < end and data[index] == 0x5D:  # ']'
                return items, index + 1
            value, index = _parse_pdf_value(data, index, end, depth + 1)
            items.append(value)
        raise ValueError("PDF array exceeds limit")
    if byte == 0x2F:  # '/'
        return _read_pdf_name(data, index, end)
    if byte == 0x28:  # '('
        return _read_pdf_literal_string(data, index, end)
    if byte == 0x3C:  # '<' hex string
        return _read_pdf_hex_string(data, index, end)
    if data.startswith(b"true", index):
        return True, index + 4
    if data.startswith(b"false", index):
        return False, index + 5
    if data.startswith(b"null", index):
        return None, index + 4
    window = data[index:min(end, index + 64)]
    match = _PDF_REF_PATTERN.match(window)
    if match:
        end_index = index + match.end()
        if end_index >= end or data[end_index] in _PDF_WS or data[end_index] in _PDF_DELIMITERS:
            return ("ref", int(match.group(1)), int(match.group(2))), end_index
    start = index
    if byte in (0x2B, 0x2D):  # '+' or '-'
        index += 1
    has_digit = False
    while index < end and (0x30 <= data[index] <= 0x39 or data[index] == 0x2E):
        has_digit = has_digit or 0x30 <= data[index] <= 0x39
        index += 1
    if not has_digit:
        raise ValueError("Unsupported PDF token")
    token = data[start:index].decode("ascii")
    return (float(token) if "." in token else int(token)), index


def _find_pdf_object(data: bytes, number: int, generation: int) -> Any | None:
    pattern = re.compile(
        rb"(?<![0-9])" + str(number).encode() + rb"\s+" + str(generation).encode() + rb"\s+obj(?![A-Za-z0-9])"
    )
    matches = 0
    for match in pattern.finditer(data):
        matches += 1
        if matches > 8:
            break
        start = match.end()
        end = min(len(data), start + _PDF_OBJECT_LIMIT)
        try:
            value, _ = _parse_pdf_value(data, start, end)
        except (ValueError, RecursionError):
            continue
        return value
    return None


def _pdf_catalog(data: bytes) -> dict[str, Any] | None:
    search_end = len(data)
    for _ in range(12):
        index = data.rfind(b"/Root", 0, search_end)
        if index < 0:
            return None
        search_end = index
        match = re.match(rb"/Root\s+(\d{1,10})\s+(\d{1,5})\s+R", data[index:index + 80])
        if not match:
            continue
        try:
            value = _find_pdf_object(data, int(match.group(1)), int(match.group(2)))
        except (ValueError, RecursionError):
            value = None
        if isinstance(value, dict):
            return value
    return None


def _decode_pdf_text_string(value: Any) -> str | None:
    if not isinstance(value, (bytes, bytearray)):
        return None
    raw = bytes(value)
    try:
        if raw.startswith(b"\xfe\xff"):
            text = raw[2:].decode("utf-16-be")
        elif raw.startswith(b"\xff\xfe"):
            text = raw[2:].decode("utf-16-le")
        else:
            text = raw.decode("latin-1")
    except UnicodeDecodeError:
        return None
    text = text.strip()
    return text or None


def inspect_pdf_structure(pdf: bytes) -> dict:
    """Inspect only the PDF Catalog for tagging markers with bounded parsing.

    Any missing/unparseable object or compressed layout returns ``unknown``;
    absence of a marker is only reported when the Catalog itself was parsed.
    """

    result = {"parsed": False, "tagged": "unknown", "structure_tree": "unknown", "language": None}
    if (
        not isinstance(pdf, (bytes, bytearray))
        or not pdf.startswith(b"%PDF-")
        or len(pdf) > MAX_COMPILED_PDF_BYTES
    ):
        return result
    data = bytes(pdf)
    try:
        catalog = _pdf_catalog(data)
    except (ValueError, RecursionError):
        catalog = None
    if catalog is None:
        return result
    result["parsed"] = True

    if "MarkInfo" not in catalog:
        result["tagged"] = "no"
    else:
        mark_info = catalog.get("MarkInfo")
        if isinstance(mark_info, tuple) and len(mark_info) == 3 and mark_info[0] == "ref":
            try:
                mark_info = _find_pdf_object(data, mark_info[1], mark_info[2])
            except (ValueError, RecursionError):
                mark_info = None
        if isinstance(mark_info, dict):
            marked = mark_info.get("Marked")
            if marked is True:
                result["tagged"] = "yes"
            elif marked is False or "Marked" not in mark_info:
                result["tagged"] = "no"
            else:
                result["tagged"] = "unknown"
        else:
            result["tagged"] = "unknown"

    if "StructTreeRoot" not in catalog or catalog.get("StructTreeRoot") is None:
        result["structure_tree"] = "missing"
    else:
        structure_root = catalog.get("StructTreeRoot")
        if isinstance(structure_root, dict):
            result["structure_tree"] = "present"
        elif isinstance(structure_root, tuple) and len(structure_root) == 3 and structure_root[0] == "ref":
            result["structure_tree"] = "present"
        else:
            result["structure_tree"] = "unknown"

    language = catalog.get("Lang")
    if isinstance(language, tuple) and len(language) == 3 and language[0] == "ref":
        try:
            language = _find_pdf_object(data, language[1], language[2])
        except (ValueError, RecursionError):
            language = None
    text = _decode_pdf_text_string(language)
    if text is not None and valid_language_tag(text):
        result["language"] = text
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


def _run_bounded_command(arguments: list[str], deadline: float, limit: int) -> tuple[int, bytes]:
    """Run one bounded child under the shared deadline and return its exit code."""

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("PDF review deadline reached")
    process = subprocess.Popen(arguments, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    watchdog = ProcessWatchdog(process, timeout=remaining, is_cancelled=lambda: False)
    monitoring = False
    output = bytearray()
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
        process.wait()
        if watchdog.reason:
            raise ValueError("PDF inspection failed")
        return (process.returncode if process.returncode is not None else -1), bytes(output)
    finally:
        if monitoring:
            watchdog.stop()
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()


def _verapdf_result(pdf: bytes, *, path: Path | None, deadline: float | None) -> dict[str, Any]:
    """Run veraPDF only when present; never infer a pass without evidence."""

    executable = shutil.which("verapdf")
    if not executable:
        return {
            "pdfua_status": "not_validated",
            "validator": "none",
            "validator_version": None,
            "failure_reason": None,
        }
    if deadline is None:
        deadline = time.monotonic() + 6

    def run(target: Path) -> tuple[int, bytes]:
        return _run_bounded_command(
            [executable, "--format", "text", "--flavour", "ua1", str(target)],
            deadline,
            512 * 1024,
        )

    try:
        if path is not None:
            returncode, output = run(path)
        else:
            with tempfile.TemporaryDirectory(prefix="latexy-pdfua-") as directory:
                target = Path(directory) / "document.pdf"
                target.write_bytes(pdf)
                returncode, output = run(target)
    except TimeoutError:
        return {
            "pdfua_status": "unavailable",
            "validator": "verapdf",
            "validator_version": None,
            "failure_reason": "verapdf_timeout",
        }
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return {
            "pdfua_status": "unavailable",
            "validator": "verapdf",
            "validator_version": None,
            "failure_reason": "verapdf_unavailable",
        }
    text = output.decode("utf-8", "replace")
    match = _VERAPDF_VERSION_PATTERN.search(text[:4096])
    version = match.group(1)[:80] if match else None
    has_pass = re.search(r"(?i)\bPASS\b", text) is not None
    has_fail = re.search(r"(?i)\bFAIL\b", text) is not None
    identity = {"validator": "verapdf", "validator_version": version}
    if returncode == 0 and has_pass and not has_fail:
        return {**identity, "pdfua_status": "pass", "failure_reason": None}
    if returncode in (0, 1) and has_fail:
        return {**identity, "pdfua_status": "fail", "failure_reason": "verapdf_failed"}
    return {**identity, "pdfua_status": "unavailable", "failure_reason": "verapdf_unavailable"}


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
) -> dict:
    """Return the bounded accessibility metadata report for exact PDF bytes."""

    report = PDFAccessibilityReport(
        compiler=_normalize_compiler(compiler),
        compiler_version=_bounded_identity_text(compiler_version, 200),
        engine_fingerprint=_bounded_identity_text(engine_fingerprint, 500),
    ).model_dump()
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
        return PDFAccessibilityReport.model_validate(report).model_dump()
    structure = inspect_pdf_structure(pdf)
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
        return PDFAccessibilityReport.model_validate(report).model_dump()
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
        return PDFAccessibilityReport.model_validate(report).model_dump()
    validator = _verapdf_result(pdf, path=path, deadline=deadline)
    report.update(validator)
    if report["pdfua_status"] == "pass":
        report["failure_reason"] = None
    elif report["failure_reason"] is None and structure["tagged"] == "no":
        report["failure_reason"] = "untagged_pdf"
    return PDFAccessibilityReport.model_validate(report).model_dump()


def review_pdf(
    pdf: bytes | None,
    document: dict,
    source: str,
    *,
    timeout: float = 6,
    compiler: str = "pdflatex",
    compiler_version: str | None = None,
    engine_fingerprint: str | None = None,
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
    }
    unavailable_accessibility = inspect_pdf_accessibility(
        pdf,
        **accessibility_identity,
        check_validator=False,
        unavailable_reason="inspection_unavailable",
    )
    unavailable = PDFQualityReport(
        status="unavailable",
        **identity,
        accessibility=unavailable_accessibility,
        warnings=[MESSAGES["unavailable"]],
    ).model_dump()
    if (not pdf or len(pdf) > MAX_COMPILED_PDF_BYTES or not pdf.startswith(b"%PDF-")
            or document.get("source_sha256") != identity["source_sha256"]
            or not all(shutil.which(tool) for tool in ("pdftotext", "pdffonts", "pdfinfo"))):
        return unavailable
    deadline = time.monotonic() + min(max(timeout, .1), 10)
    try:
        with tempfile.TemporaryDirectory(prefix="latexy-pdf-review-") as directory:
            root = Path(directory)
            path = root / "document.pdf"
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
            accessibility = inspect_pdf_accessibility(
                pdf,
                **accessibility_identity,
                deadline=deadline,
                path=path,
                check_validator=True,
            )
            return PDFQualityReport(
                status="checked",
                **identity,
                accessibility=accessibility,
                **report,
            ).model_dump()
    except (OSError, ValueError, ET.ParseError, TimeoutError, RuntimeError, subprocess.TimeoutExpired):
        return unavailable
