"""Isolated, metered PDF catalog parser for accessibility metadata.

This module is executed as a short-lived child process by ``quality.py``. It
reads at most one bounded PDF from stdin and emits one small JSON structure
record on stdout. Parsing is metered (tokens, decompressed bytes, object
lookups) and the parent enforces a hard wall-clock deadline and, on POSIX, CPU
and address-space limits. Missing or damaged input is reported conservatively as
unknown rather than inferred as untagged.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import zlib
from typing import Any

_ENV_TIMEOUT = "LATEXY_PDF_STRUCTURE_TIMEOUT"
_ENV_MEMORY_BYTES = "LATEXY_PDF_STRUCTURE_MEMORY_BYTES"
_ENV_MAX_INPUT_BYTES = "LATEXY_PDF_STRUCTURE_MAX_INPUT_BYTES"
_DEFAULT_TIMEOUT_SECONDS = 3.0
_DEFAULT_MEMORY_BYTES = 512 * 1024 * 1024
_MAX_INPUT_BYTES = 20 * 1024 * 1024
_MAX_DECOMPRESSED_STREAM_BYTES = 4 * 1024 * 1024
_MAX_TOTAL_DECOMPRESSED_BYTES = 16 * 1024 * 1024
_MAX_XREF_SECTIONS = 32
_MAX_XREF_ENTRIES = 65536
_MAX_OBJECT_LOOKUPS = 2048
_MAX_OBJECT_STREAM_OBJECTS = 20000
_MAX_PARSE_TOKENS = 2_000_000
_OBJECT_CUE_RE = re.compile(rb"^(\d+)\s+(\d+)\s+obj\b")
_TRAILER_LINE_RE = re.compile(rb"^trailer(?:\s|$)")


class _PDFParseBudgetExceeded(ValueError):
    """Raised when bounded PDF parsing exceeds a size/time/object budget."""


class _PDFBytesReader:
    """Non-copying, seekable binary reader over an immutable bytes object."""

    __slots__ = ("_data", "_pos")

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        total = len(self._data)
        if size is None or size < 0:
            end = total
        else:
            end = min(total, self._pos + size)
        chunk = self._data[self._pos : end]
        self._pos = end
        return chunk

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            position = offset
        elif whence == 1:
            position = self._pos + offset
        elif whence == 2:
            position = len(self._data) + offset
        else:
            raise ValueError("invalid seek origin")
        self._pos = max(0, min(len(self._data), position))
        return self._pos

    def tell(self) -> int:
        return self._pos


class _PDFParseBudget:
    def __init__(self, size: int, timeout: float) -> None:
        self.size = size
        self.deadline = time.monotonic() + timeout
        self.tokens = 0
        self.decompressed_bytes = 0
        self.object_lookups = 0
        self.object_stream_objects = 0

    def tick(self, *, tokens: int = 1) -> None:
        self.tokens += tokens
        if self.tokens > _MAX_PARSE_TOKENS:
            raise _PDFParseBudgetExceeded("PDF token budget exceeded")
        if time.monotonic() > self.deadline:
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
            output.extend(data[index : index + count])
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


def _bounded_pdf_catalog(data: bytes, timeout: float) -> tuple[Any, Any] | None:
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

    try:
        from pdfminer.pdfdocument import LITERAL_OBJSTM, LITERAL_XREF
    except ImportError:  # pragma: no cover
        LITERAL_XREF = None
        LITERAL_OBJSTM = None

    budget = _PDFParseBudget(len(data), timeout)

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

    class BoundedStreamParser(PDFStreamParser):
        def nexttoken(self):
            budget.tick()
            return super().nexttoken()

        def nextline(self):
            budget.tick()
            return super().nextline()

    class BoundedDocument(PDFDocument):
        def __init__(self, parser):
            # pdfminer's implicit fallback runs an unmetered stream parser and
            # can examine stale trailers. Disable it and use the bounded fallback
            # below instead.
            self._fallback_requested = False
            super().__init__(parser, caching=True, fallback=False)

        def find_xref(self, parser):
            try:
                return super().find_xref(parser)
            except PDFNoValidXRef:
                self._fallback_requested = True
                return 0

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
            parser = BoundedStreamParser(stream_data)
            parser.set_document(self)
            objects: list[Any] = []
            try:
                while len(objects) <= _MAX_OBJECT_STREAM_OBJECTS:
                    (_, obj) = parser.nextobject()
                    objects.append(obj)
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
                if start_object < 0 or count < 0:
                    raise PDFNoValidXRef("Invalid PDF xref subsection range")
                if entries + count > _MAX_XREF_ENTRIES:
                    raise _PDFParseBudgetExceeded("PDF xref entry budget exceeded")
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
            valid_type = type_value is LITERAL_XREF if LITERAL_XREF is not None else str(type_value) == "/XRef"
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
                    raise _PDFParseBudgetExceeded("PDF xref stream entry budget exceeded")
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

        def _load_bounded_fallback(self, parser):
            """Scan a damaged/no-xref PDF using only bounded parser operations.

            The last trailer in the file is authoritative for incremental updates;
            an earlier trailer is never reused when the latest revision cannot be
            parsed. Compressed object streams are not expanded in fallback mode
            because a trustworthy xref is required to index them safely.
            """

            offsets: dict[int, tuple[int | None, int, int]] = {}
            trailer_pos: int | None = None
            parser.seek(0)
            parser.reset()
            while True:
                try:
                    (pos, line) = parser.nextline()
                except PSEOF:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                if _TRAILER_LINE_RE.match(stripped):
                    trailer_pos = pos
                    continue
                match = _OBJECT_CUE_RE.match(stripped)
                if not match:
                    continue
                object_id = int(match.group(1))
                generation = int(match.group(2))
                if object_id < 0 or generation < 0:
                    raise PDFNoValidXRef("Invalid fallback PDF object header")
                if object_id not in offsets and len(offsets) >= _MAX_XREF_ENTRIES:
                    raise _PDFParseBudgetExceeded("PDF fallback object budget exceeded")
                offsets[object_id] = (None, pos, generation)
                resume = parser.bufpos + parser.charpos
                parser.seek(pos)
                parser.reset()
                try:
                    (_, obj) = parser.nextobject()
                except _PDFParseBudgetExceeded:
                    raise
                except Exception:
                    parser.seek(resume)
                    parser.reset()
                    continue
                if isinstance(obj, PDFStream):
                    stream_type = obj.get("Type")
                    is_objstm = (
                        (LITERAL_OBJSTM is not None and stream_type is LITERAL_OBJSTM)
                        or str(stream_type) == "/ObjStm"
                    )
                    if not is_objstm and obj.get("N") is not None and obj.get("First") is not None:
                        is_objstm = True
                    if is_objstm:
                        raise _PDFParseBudgetExceeded(
                            "PDF fallback cannot expand compressed object streams"
                        )

            if trailer_pos is None:
                raise PDFNoValidXRef("No PDF trailer found")
            parser.seek(trailer_pos)
            parser.reset()
            try:
                (_, keyword) = parser.nexttoken()
                if keyword is not KWD(b"trailer"):
                    raise PDFNoValidXRef("Invalid fallback PDF trailer")
                try:
                    (_, trailer_value) = parser.nextobject()
                except PSEOF:
                    # PDFParser only flushes a bare dictionary when a following
                    # startxref keyword is present. Damaged trailers without one
                    # still leave the parsed dictionary on the parser stack.
                    pending = parser.pop(1)
                    if not pending:
                        raise PDFNoValidXRef("Unexpected fallback PDF trailer EOF")
                    (_, trailer_value) = pending[0]
            except PSEOF as exc:
                raise PDFNoValidXRef("Unexpected fallback PDF trailer EOF") from exc
            if not isinstance(trailer_value, dict):
                raise PDFNoValidXRef("Invalid fallback PDF trailer dictionary")
            if "Encrypt" in trailer_value:
                raise PDFSyntaxError("Encrypted PDFs are not inspected")
            xref = PDFXRef()
            xref.offsets = offsets
            xref.trailer = dict(trailer_value)
            return xref

        def _read_xref_chain(self, parser, start, xrefs):
            pending: list[Any] = [start]
            seen: set[int] = set()
            while pending:
                if len(xrefs) >= _MAX_XREF_SECTIONS:
                    raise _PDFParseBudgetExceeded("PDF xref section budget exceeded")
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

        def read_xref_from(self, parser, start, xrefs):
            if self._fallback_requested:
                self._fallback_requested = False
                xrefs.clear()
                xrefs.append(self._load_bounded_fallback(parser))
                return
            try:
                self._read_xref_chain(parser, start, xrefs)
            except PDFNoValidXRef:
                xrefs.clear()
                xrefs.append(self._load_bounded_fallback(parser))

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
        parser = BoundedParser(_PDFBytesReader(data))
        document = BoundedDocument(parser)
        catalog = document.catalog
        if not isinstance(catalog, dict) or not catalog:
            return None
        return catalog, resolve
    except Exception:
        return None


def analyze_pdf_structure(pdf: bytes, timeout: float) -> dict[str, Any]:
    """Return bounded structure metadata without echoing document content."""

    result: dict[str, Any] = {
        "parsed": False,
        "tagged": "unknown",
        "structure_tree": "unknown",
        "language": None,
    }
    if (
        not isinstance(pdf, (bytes, bytearray))
        or not pdf.startswith(b"%PDF-")
        or len(pdf) > _MAX_INPUT_BYTES
    ):
        return result
    parsed = _bounded_pdf_catalog(bytes(pdf), timeout)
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
        if isinstance(structure_root, dict) or isinstance(resolved_root, dict):
            result["structure_tree"] = "present"
        else:
            # A dangling/cyclic/non-dictionary indirect pointer is unverifiable,
            # never evidence that a structure tree is present.
            result["structure_tree"] = "unknown"

    language = resolve(catalog.get("Lang"))
    text = _decode_pdf_text_string(language)
    if isinstance(text, str) and len(text) <= 35 and not any(ord(char) < 32 for char in text):
        result["language"] = text
    return result


def _clamp_rlimit(limit: int, current_hard: int) -> int:
    if current_hard != -1 and current_hard < limit:
        return max(1, current_hard)
    return max(1, limit)


def _apply_resource_limits(timeout: float, memory_bytes: int) -> None:
    if os.name != "posix":  # pragma: no cover - Windows relies on parent kill
        return
    try:
        import resource
    except ImportError:  # pragma: no cover
        return
    cpu_soft = max(1, int(timeout) + 1)
    cpu_hard = cpu_soft + 2
    try:
        _, hard_cpu = resource.getrlimit(resource.RLIMIT_CPU)
        cpu_hard = _clamp_rlimit(cpu_hard, hard_cpu)
        cpu_soft = min(cpu_soft, cpu_hard)
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_soft, cpu_hard))
    except (ValueError, OSError):
        pass
    try:
        _, hard_mem = resource.getrlimit(resource.RLIMIT_AS)
        memory_limit = _clamp_rlimit(memory_bytes, hard_mem)
        resource.setrlimit(resource.RLIMIT_AS, (memory_limit, memory_limit))
    except (ValueError, OSError):
        pass


def _env_float(name: str, default: float, *, maximum: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return min(value, maximum)


def _env_int(name: str, default: int, *, maximum: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if value <= 0:
        return default
    return min(value, maximum)


def _read_bounded_stdin(max_input: int) -> bytes | None:
    """Read at most ``max_input`` bytes from stdin without buffering excess."""

    stream = sys.stdin.buffer
    chunks: list[bytes] = []
    total = 0
    while total <= max_input:
        chunk = stream.read(min(65536, max_input + 1 - total))
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        total += len(chunk)
    return None


def main() -> int:
    """Standalone entry point: read one bounded PDF on stdin, emit JSON."""

    if os.name == "posix":
        # The parent normally creates a new session/process group for us.
        # Fall back to creating one when invoked directly by an operator/test.
        try:
            if os.getpgrp() != os.getpid():
                os.setsid()
        except (AttributeError, OSError):  # pragma: no cover
            pass
    timeout = _env_float(_ENV_TIMEOUT, _DEFAULT_TIMEOUT_SECONDS, maximum=10.0)
    memory_bytes = _env_int(
        _ENV_MEMORY_BYTES, _DEFAULT_MEMORY_BYTES, maximum=4 * 1024 * 1024 * 1024
    )
    max_input = _env_int(_ENV_MAX_INPUT_BYTES, _MAX_INPUT_BYTES, maximum=_MAX_INPUT_BYTES)
    _apply_resource_limits(timeout, memory_bytes)
    result: dict[str, Any] = {
        "parsed": False,
        "tagged": "unknown",
        "structure_tree": "unknown",
        "language": None,
    }
    try:
        pdf = _read_bounded_stdin(max_input)
        if isinstance(pdf, (bytes, bytearray)) and len(pdf) <= max_input:
            result = analyze_pdf_structure(bytes(pdf), timeout)
    except Exception:
        result = {
            "parsed": False,
            "tagged": "unknown",
            "structure_tree": "unknown",
            "language": None,
        }
    try:
        payload = json.dumps(result, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        sys.stdout.buffer.write(payload)
        sys.stdout.buffer.flush()
    except (OSError, ValueError):
        pass
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via child process
    raise SystemExit(main())
