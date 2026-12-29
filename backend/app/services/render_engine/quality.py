"""Bounded checks on exact PDF bytes, independent of source-based ATS scores.

These diagnostics cannot prove visual quality or an ATS vendor's reading order.
They run after preview publication and never fetch hyperlink destinations.
"""
from __future__ import annotations

import hashlib
import io
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
import zlib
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
    compiler: str = Field(default="unknown", pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    compiler_version: str | None = Field(default=None, max_length=200)
    engine_fingerprint: str | None = Field(default=None, max_length=500)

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
_MAX_DECOMPRESSED_STREAM_BYTES = 4 * 1024 * 1024
_MAX_TOTAL_DECOMPRESSED_BYTES = 16 * 1024 * 1024
_MAX_XREF_SECTIONS = 32
_MAX_XREF_ENTRIES = 65536
_MAX_OBJECT_LOOKUPS = 2048
_MAX_OBJECT_STREAM_OBJECTS = 20000
_MAX_PARSE_TOKENS = 2_000_000
_VERAPDF_TIMEOUT_SECONDS = 20.0
_VERAPDF_VERSION_BUDGET_SECONDS = 3.0
_VERAPDF_VERSION_PATTERN = re.compile(
    r"(?i)\bveraPDF\s+v?([0-9]+(?:\.[0-9]+){0,3}(?:[-+][A-Za-z0-9.]+)?)"
)
_VERAPDF_BARE_VERSION_PATTERN = re.compile(
    r"(?im)^\s*v?([0-9]+(?:\.[0-9]+){1,3}(?:[-+][A-Za-z0-9.]+)?)\s*$"
)


class _PDFParseBudgetExceeded(ValueError):
    """Raised when bounded PDF parsing exceeds a size/time/object budget."""


class _PDFParseBudget:
    def __init__(self, size: int) -> None:
        self.size = size
        self.deadline = time.monotonic() + _PDF_PARSE_SECONDS
        self.tokens = 0
        self.decompressed_bytes = 0
        self.object_lookups = 0
        self.object_stream_objects = 0

    def tick(self, *, tokens: int = 1) -> None:
        self.tokens += tokens
        if self.tokens > _MAX_PARSE_TOKENS:
            raise _PDFParseBudgetExceeded("PDF token budget exceeded")
        if self.tokens % 1024 == 0 and time.monotonic() > self.deadline:
            raise _PDFParseBudgetExceeded("PDF parse deadline reached")

    def add_decompressed(self, amount: int) -> None:
        self.decompressed_bytes += amount
        if (
            amount > _MAX_DECOMPRESSED_STREAM_BYTES
            or self.decompressed_bytes > _MAX_TOTAL_DECOMPRESSED_BYTES
        ):
            raise _PDFParseBudgetExceeded("PDF decompressed stream budget exceeded")

    def consume_lookup(self) -> None:
        self.object_lookups += 1
        if self.object_lookups > _MAX_OBJECT_LOOKUPS:
            raise _PDFParseBudgetExceeded("PDF object lookup budget exceeded")


def _bounded_flate_decompress(data: bytes, limit: int) -> bytes:
    try:
        decompressor = zlib.decompressobj()
        output = decompressor.decompress(data, limit + 1)
        if len(output) > limit or decompressor.unconsumed_tail:
            raise _PDFParseBudgetExceeded("PDF stream exceeds decompression limit")
        tail = decompressor.flush(limit + 1 - len(output))
        if len(output) + len(tail) > limit:
            raise _PDFParseBudgetExceeded("PDF stream exceeds decompression limit")
        if not decompressor.eof:
            raise ValueError("Truncated PDF compressed stream")
        return output + tail
    except zlib.error as exc:
        raise ValueError("Invalid PDF compressed stream") from exc


def _bounded_runlength_decode(data: bytes, limit: int) -> bytes:
    output = bytearray()
    index = 0
    while index < len(data):
        length = data[index]
        index += 1
        if length == 128:
            break
        if length < 128:
            count = length + 1
            if index + count > len(data) or len(output) + count > limit:
                raise _PDFParseBudgetExceeded("PDF runlength stream exceeds limit")
            output.extend(data[index:index + count])
            index += count
        else:
            if index >= len(data):
                raise ValueError("Truncated PDF runlength stream")
            count = 257 - length
            if len(output) + count > limit:
                raise _PDFParseBudgetExceeded("PDF runlength stream exceeds limit")
            output.extend(bytes([data[index]]) * count)
            index += 1
    return bytes(output)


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


def _bounded_pdf_catalog(data: bytes) -> tuple[Any, str | None] | None:
    """Parse the latest PDF revision with pdfminer under strict bounds."""

    try:
        from pdfminer.pdfdocument import (
            PDFDocument,
            PDFNoValidXRef,
            PDFSyntaxError,
            PDFXRef,
            PDFXRefStream,
        )
        from pdfminer.pdfparser import KWD, PSEOF, PDFParser, PDFStreamParser
        from pdfminer.pdftypes import (
            LITERALS_ASCII85_DECODE,
            LITERALS_ASCIIHEX_DECODE,
            LITERALS_FLATE_DECODE,
            LITERALS_RUNLENGTH_DECODE,
            PDFObjRef,
            PDFStream,
            apply_png_predictor,
            apply_tiff_predictor,
            ascii85decode,
            asciihexdecode,
            int_value,
        )
        from pdfminer.utils import choplist
    except ImportError:  # pragma: no cover - dependency is pinned in requirements
        return None

    budget = _PDFParseBudget(len(data))

    class BoundedStream(PDFStream):
        def __init__(self, attrs, rawdata, decipher=None):
            super().__init__(attrs, rawdata, decipher)
            self._budget = budget

        def decode(self) -> None:
            if self.data is not None:
                return
            if self.decipher is not None:
                raise ValueError("Encrypted PDF streams are not inspected")
            stream_data = self.rawdata or b""
            filters = self.get_filters()
            if len(filters) > 4:
                raise _PDFParseBudgetExceeded("PDF filter chain exceeds limit")
            for name, params in filters:
                if name in LITERALS_FLATE_DECODE:
                    stream_data = _bounded_flate_decompress(
                        stream_data, _MAX_DECOMPRESSED_STREAM_BYTES
                    )
                elif name in LITERALS_ASCIIHEX_DECODE:
                    stream_data = asciihexdecode(stream_data)
                elif name in LITERALS_ASCII85_DECODE:
                    stream_data = ascii85decode(stream_data)
                elif name in LITERALS_RUNLENGTH_DECODE:
                    stream_data = _bounded_runlength_decode(
                        stream_data, _MAX_DECOMPRESSED_STREAM_BYTES
                    )
                else:
                    raise ValueError("Unsupported PDF stream filter")
                if len(stream_data) > _MAX_DECOMPRESSED_STREAM_BYTES:
                    raise _PDFParseBudgetExceeded("PDF stream exceeds decompression limit")
                if params and "Predictor" in params:
                    predictor = int_value(params["Predictor"])
                    if predictor == 1:
                        pass
                    elif predictor == 2:
                        colors = int_value(params.get("Colors", 1))
                        columns = int_value(params.get("Columns", 1))
                        bits = int_value(params.get("BitsPerComponent", 8))
                        if not (1 <= colors <= 32 and 1 <= columns <= 100_000 and bits in (1, 2, 4, 8, 16)):
                            raise ValueError("Invalid PDF predictor parameters")
                        stream_data = apply_tiff_predictor(colors, columns, bits, stream_data)
                    elif isinstance(predictor, int) and predictor >= 10:
                        colors = int_value(params.get("Colors", 1))
                        columns = int_value(params.get("Columns", 1))
                        bits = int_value(params.get("BitsPerComponent", 8))
                        if not (1 <= colors <= 32 and 1 <= columns <= 100_000 and bits in (1, 2, 4, 8, 16)):
                            raise ValueError("Invalid PDF predictor parameters")
                        stream_data = apply_png_predictor(
                            predictor, colors, columns, bits, stream_data
                        )
                    else:
                        raise ValueError("Unsupported PDF predictor")
                    if len(stream_data) > _MAX_DECOMPRESSED_STREAM_BYTES:
                        raise _PDFParseBudgetExceeded("PDF stream exceeds decompression limit")
            self._budget.add_decompressed(len(stream_data))
            self.data = stream_data
            self.rawdata = None

    class BoundedParser(PDFParser):
        def __init__(self, fp):
            super().__init__(fp)

        def nexttoken(self):
            budget.tick()
            return super().nexttoken()

        def nextline(self):
            budget.tick()
            return super().nextline()

        def do_keyword(self, pos, token):
            if token is not self.KEYWORD_STREAM:
                super().do_keyword(pos, token)
                return
            popped = self.pop(1)
            try:
                ((_, dictionary),) = popped
            except (ValueError, TypeError) as exc:
                raise PDFSyntaxError("Invalid stream dictionary") from exc
            if not isinstance(dictionary, dict):
                raise PDFSyntaxError("Invalid stream dictionary")
            length = dictionary.get("Length")
            if isinstance(length, bool) or not isinstance(length, int) or length < 0:
                raise PDFSyntaxError("Invalid stream length")
            if length > budget.size:
                raise _PDFParseBudgetExceeded("PDF stream length exceeds file size")
            self.seek(pos)
            try:
                (_, line) = self.nextline()  # 'stream'
            except PSEOF as exc:
                raise PDFSyntaxError("Unexpected PDF stream EOF") from exc
            start = pos + len(line)
            self.fp.seek(start)
            stream_bytes = self.fp.read(length)
            if len(stream_bytes) != length:
                raise PDFSyntaxError("Truncated PDF stream")
            self.seek(start + length)
            end_position = None
            for _ in range(16):
                try:
                    (line_position, trailer_line) = self.nextline()
                except PSEOF as exc:
                    raise PDFSyntaxError("Unterminated PDF stream") from exc
                if b"endstream" in trailer_line:
                    end_position = line_position + trailer_line.index(b"endstream")
                    break
                budget.tick()
            if end_position is None:
                raise PDFSyntaxError("Invalid PDF stream boundary")
            self.seek(end_position)
            self.push(
                (pos, BoundedStream(dictionary, bytes(stream_bytes), self.doc.decipher if self.doc else None))
            )

    class BoundedDocument(PDFDocument):
        def __init__(self, parser):
            # pdfminer's fallback scan only runs when no startxref/xref exists
            # (old minimal tooling); it still parses through the bounded parser.
            super().__init__(parser, caching=True, fallback=True)

        def getobj(self, objid):
            if not isinstance(objid, int) or isinstance(objid, bool) or objid < 0:
                raise PDFSyntaxError("Invalid PDF object id")
            if objid not in self._cached_objs:
                budget.consume_lookup()
            return super().getobj(objid)

        def _get_objects(self, stream):
            if not isinstance(stream, PDFStream):
                raise PDFSyntaxError("Invalid PDF object stream")
            count = stream.get("N")
            if not isinstance(count, int) or isinstance(count, bool) or not 0 <= count <= _MAX_OBJECT_STREAM_OBJECTS:
                raise _PDFParseBudgetExceeded("PDF object stream count exceeds limit")
            stream_data = stream.get_data()
            parser = PDFStreamParser(stream_data)
            parser.set_document(self)
            objects: list[Any] = []
            try:
                while len(objects) <= _MAX_OBJECT_STREAM_OBJECTS:
                    (_, obj) = parser.nextobject()
                    objects.append(obj)
                    budget.tick()
                    budget.object_stream_objects += 1
                    if budget.object_stream_objects > _MAX_OBJECT_STREAM_OBJECTS * 4:
                        raise _PDFParseBudgetExceeded("PDF object budget exceeded")
            except PSEOF:
                pass
            return objects, count

        def _load_xref_table(self, parser):
            offsets: dict[int, tuple[int | None, int, int]] = {}
            entries = 0
            while True:
                try:
                    (pos, line) = parser.nextline()
                except PSEOF as exc:
                    raise PDFNoValidXRef("Unexpected PDF xref EOF") from exc
                line = line.strip()
                if not line:
                    continue
                if line.startswith(b"trailer"):
                    parser.seek(pos)
                    break
                fields = line.split()
                if len(fields) != 2:
                    raise PDFNoValidXRef("Invalid PDF xref subsection")
                try:
                    start_object, count = int(fields[0]), int(fields[1])
                except ValueError as exc:
                    raise PDFNoValidXRef("Invalid PDF xref subsection numbers") from exc
                if start_object < 0 or count < 0 or entries + count > _MAX_XREF_ENTRIES:
                    raise PDFNoValidXRef("PDF xref entry budget exceeded")
                for object_id in range(start_object, start_object + count):
                    entries += 1
                    try:
                        (_, entry_line) = parser.nextline()
                    except PSEOF as exc:
                        raise PDFNoValidXRef("Unexpected PDF xref entry EOF") from exc
                    parts = entry_line.strip().split()
                    if len(parts) != 3:
                        raise PDFNoValidXRef("Invalid PDF xref entry")
                    position_raw, generation_raw, usage = parts
                    if usage != b"n":
                        continue
                    try:
                        position = int(position_raw)
                        generation = int(generation_raw)
                    except (TypeError, ValueError):
                        continue
                    if 0 <= position < budget.size:
                        offsets[object_id] = (None, position, generation)
            try:
                (_, keyword) = parser.nexttoken()
                if keyword is not KWD(b"trailer"):
                    raise PDFNoValidXRef("Invalid PDF trailer")
                (_, trailer_value) = parser.nextobject()
            except PSEOF as exc:
                raise PDFNoValidXRef("Unexpected PDF trailer EOF") from exc
            if not isinstance(trailer_value, dict):
                raise PDFNoValidXRef("Invalid PDF trailer dictionary")
            xref = PDFXRef()
            xref.offsets = offsets
            xref.trailer = dict(trailer_value)
            return xref

        def _load_xref_stream(self, parser):
            try:
                (_, object_id) = parser.nexttoken()
                (_, generation) = parser.nexttoken()
                (_, keyword) = parser.nexttoken()
                if not isinstance(object_id, int) or not isinstance(generation, int):
                    raise PDFNoValidXRef("Invalid PDF xref stream header")
                if keyword is not KWD(b"obj"):
                    raise PDFNoValidXRef("Invalid PDF xref stream keyword")
                (_, stream) = parser.nextobject()
            except PSEOF as exc:
                raise PDFNoValidXRef("Unexpected PDF xref stream EOF") from exc
            if not isinstance(stream, PDFStream):
                raise PDFNoValidXRef("Invalid PDF xref stream object")
            type_value = stream.get("Type")
            try:
                from pdfminer.pdfdocument import LITERAL_XREF

                valid_type = type_value is LITERAL_XREF
            except ImportError:  # pragma: no cover
                valid_type = str(type_value) == "/XRef"
            if not valid_type:
                raise PDFNoValidXRef("Invalid PDF xref stream type")
            index_value = stream.get("Index")
            if index_value is None:
                size = stream.get("Size")
                if not isinstance(size, int) or isinstance(size, bool) or not 0 <= size <= _MAX_XREF_ENTRIES:
                    raise PDFNoValidXRef("Invalid PDF xref stream size")
                index_array = [0, size]
            else:
                index_array = index_value
            if not isinstance(index_array, (list, tuple)) or len(index_array) % 2 or len(index_array) > 1024:
                raise PDFNoValidXRef("Invalid PDF xref stream index")
            ranges: list[tuple[int, int]] = []
            total = 0
            for first, second in choplist(2, index_array):
                if (
                    not isinstance(first, int)
                    or isinstance(first, bool)
                    or not isinstance(second, int)
                    or isinstance(second, bool)
                    or first < 0
                    or second < 0
                ):
                    raise PDFNoValidXRef("Invalid PDF xref stream range")
                total += second
                if total > _MAX_XREF_ENTRIES:
                    raise PDFNoValidXRef("PDF xref stream entry budget exceeded")
                ranges.append((first, second))
            widths = stream.get("W")
            if (
                not isinstance(widths, (list, tuple))
                or len(widths) != 3
                or any(
                    not isinstance(width, int)
                    or isinstance(width, bool)
                    or not 0 <= width <= 8
                    for width in widths
                )
            ):
                raise PDFNoValidXRef("Invalid PDF xref stream widths")
            width_sum = sum(widths)
            if width_sum <= 0:
                raise PDFNoValidXRef("Invalid PDF xref stream width")
            stream_data = stream.get_data()
            if len(stream_data) < width_sum * total:
                raise PDFNoValidXRef("Truncated PDF xref stream")
            xref = PDFXRefStream()
            xref.ranges = ranges
            xref.fl1, xref.fl2, xref.fl3 = widths
            xref.entlen = width_sum
            xref.data = stream_data
            xref.trailer = dict(stream.attrs)
            return xref

        def read_xref_from(self, parser, start, xrefs):
            pending = [start]
            seen: set[int] = set()
            while pending:
                if len(xrefs) >= _MAX_XREF_SECTIONS:
                    raise PDFNoValidXRef("PDF xref section budget exceeded")
                offset = pending.pop(0)
                if (
                    not isinstance(offset, int)
                    or isinstance(offset, bool)
                    or offset < 0
                    or offset >= budget.size
                ):
                    raise PDFNoValidXRef("PDF xref offset out of range")
                if offset in seen:
                    raise PDFNoValidXRef("Cyclic PDF xref chain")
                seen.add(offset)
                parser.seek(offset)
                parser.reset()
                try:
                    (_, token) = parser.nexttoken()
                except PSEOF as exc:
                    raise PDFNoValidXRef("Unexpected PDF xref EOF") from exc
                if isinstance(token, int):
                    parser.seek(offset)
                    parser.reset()
                    xref = self._load_xref_stream(parser)
                else:
                    if token is parser.KEYWORD_XREF:
                        parser.nextline()
                    xref = self._load_xref_table(parser)
                xrefs.append(xref)
                trailer = xref.get_trailer()
                if not isinstance(trailer, dict):
                    raise PDFNoValidXRef("Invalid PDF trailer")
                if "Encrypt" in trailer:
                    raise PDFSyntaxError("Encrypted PDFs are not inspected")
                for key in ("XRefStm", "Prev"):
                    if key in trailer:
                        candidate = int_value(trailer[key])
                        if isinstance(candidate, int) and not isinstance(candidate, bool):
                            pending.append(candidate)

    def resolve(value: Any, depth: int = 0, seen: frozenset[int] = frozenset()) -> Any:
        while isinstance(value, PDFObjRef):
            object_id = getattr(value, "objid", None)
            if (
                depth > 8
                or not isinstance(object_id, int)
                or object_id < 0
                or object_id in seen
            ):
                return None
            seen = seen | {object_id}
            try:
                value = document.getobj(object_id)
            except Exception:
                return None
            depth += 1
        return value

    try:
        parser = BoundedParser(io.BytesIO(data))
        document = BoundedDocument(parser)
        catalog = document.catalog
        if not isinstance(catalog, dict):
            return None
        return catalog, resolve
    except Exception:
        return None


def _inspect_pdf_catalog(data: bytes) -> tuple[Any, Any] | None:
    try:
        return _bounded_pdf_catalog(data)
    except Exception:
        return None


def inspect_pdf_structure(pdf: bytes) -> dict:
    """Inspect only the latest PDF Catalog for tagging markers with bounded parsing.

    pdfminer resolves xref streams, compressed object streams and incremental
    updates. Any missing/unparseable/encrypted/oversized object returns
    ``unknown``; absence of a marker is reported only when the Catalog parsed.
    """

    result = {"parsed": False, "tagged": "unknown", "structure_tree": "unknown", "language": None}
    if (
        not isinstance(pdf, (bytes, bytearray))
        or not pdf.startswith(b"%PDF-")
        or len(pdf) > MAX_COMPILED_PDF_BYTES
    ):
        return result
    parsed = _inspect_pdf_catalog(bytes(pdf))
    if parsed is None:
        return result
    catalog, resolve = parsed
    result["parsed"] = True

    if "MarkInfo" not in catalog:
        result["tagged"] = "no"
    else:
        mark_info = resolve(catalog.get("MarkInfo"))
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
        resolved_root = resolve(structure_root)
        if isinstance(structure_root, dict) or resolved_root is not None:
            result["structure_tree"] = "present"
        elif type(structure_root).__name__ == "PDFObjRef":
            result["structure_tree"] = "present"
        else:
            result["structure_tree"] = "unknown"

    language = resolve(catalog.get("Lang"))
    text = _decode_pdf_text_string(language)
    normalized = normalize_language_tag(text)
    if normalized is not None:
        result["language"] = normalized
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
    except Exception:
        return None
    if returncode != 0:
        return None
    return _parse_verapdf_version(output)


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
        deadline = time.monotonic() + _VERAPDF_TIMEOUT_SECONDS
    version = _verapdf_version(executable, deadline)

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
            "validator_version": version,
            "failure_reason": "verapdf_timeout",
        }
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return {
            "pdfua_status": "unavailable",
            "validator": "verapdf",
            "validator_version": version,
            "failure_reason": "verapdf_unavailable",
        }
    text = output.decode("utf-8", "replace")
    if version is None:
        match = _VERAPDF_VERSION_PATTERN.search(text[:4096])
        if match:
            version = match.group(1)[:80]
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

    def unavailable_report() -> dict:
        accessibility = inspect_pdf_accessibility(
            pdf,
            **accessibility_identity,
            check_validator=False,
            unavailable_reason="inspection_unavailable",
        )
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
    except (OSError, ValueError, ET.ParseError, TimeoutError, RuntimeError, subprocess.TimeoutExpired):
        return unavailable_report()
