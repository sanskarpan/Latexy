"""Exact-PDF diagnostics must expose clipping and never certify failed inspection."""
import json
import multiprocessing
import os
import subprocess
import sys
import time
import zlib
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from app.services.render_engine import quality, tool_identity


def xml(word="Readable", *, x=10, x2=70, height=11):
    return (f'<html><page width="100" height="200"><word xMin="{x}" yMin="10" '
            f'xMax="{x2}" yMax="{10 + height}">{word}</word></page></html>').encode()


def test_clipped_text_and_missing_field_are_reported_separately():
    report = quality.inspect_boxes(xml(x2=130), {"nodes": [{"text": "Readable"}, {"text": "Lost label"}]})
    assert report["missing_field_count"] == 1
    assert report["warnings"] == [quality.MESSAGES["off_page"], quality.MESSAGES["missing_fields"]]


@pytest.mark.parametrize("x2", ["nan", "inf", 9])
def test_invalid_pdf_geometry_never_passes(x2):
    with pytest.raises(ValueError):
        quality.inspect_boxes(xml(x2=x2), {"nodes": []})


def test_ligature_normalization_and_readability_diagnostic():
    report = quality.inspect_boxes(xml("ﬁrm", height=3), {"nodes": [{"text": "firm"}]})
    assert report["missing_field_count"] == 0
    assert report["warnings"] == [quality.MESSAGES["small_text"]]


def test_template_punctuation_is_not_a_missing_field_but_skill_symbols_stay_distinct():
    report = quality.inspect_boxes(xml("Engineering,"), {"nodes": [{"text": "Engineering"}]})
    assert report["missing_field_count"] == 0
    report = quality.inspect_boxes(xml("C++"), {"nodes": [{"text": "C"}]})
    assert report["missing_field_count"] == 1


def test_managed_hidden_or_ambiguous_fields_are_not_reported_as_lost():
    report = quality.inspect_boxes(xml(), {"source_mode": "managed", "nodes": [
        {"text": "Readable", "source_span": {"start": 0, "end": 8}},
        {"text": "Hidden field", "source_span": None},
    ]})
    assert report["missing_field_count"] == 0 and not report["warnings"]
    assert report["checks"]["field_presence"] == "partial"


def test_managed_extraction_order_checks_only_unique_source_fields():
    document = {"source_mode": "managed", "nodes": [
        {"text": "First", "source_span": {"start": 10, "end": 15}},
        {"text": "Second", "source_span": {"start": 30, "end": 36}},
    ]}
    report = quality.inspect_boxes(xml("Second First"), document)
    assert report["checks"]["extraction_order"] == "partial"
    assert quality.MESSAGES["extraction_order"] in report["warnings"]
    report = quality.inspect_boxes(xml("First Second"), document)
    assert quality.MESSAGES["extraction_order"] not in report["warnings"]
    report = quality.inspect_boxes(xml("First Second First"), document)
    assert report["checks"]["extraction_order"] == "unavailable"


def test_observed_overlapping_lines_remain_a_partial_spacing_diagnostic():
    value = b'''<html><page width="100" height="200"><block>
    <line><word xMin="10" yMin="10" xMax="30" yMax="20">First</word></line>
    <line><word xMin="10" yMin="17" xMax="30" yMax="27">Second</word></line>
    </block></page></html>'''
    report = quality.inspect_boxes(value, {"nodes": []})
    assert report["checks"]["line_spacing"] == "partial"
    assert quality.MESSAGES["line_overlap"] in report["warnings"]
    assert report["checks"]["extraction_order"] == "unavailable"


def test_missing_inspector_or_source_mismatch_is_explicit_and_spawns_nothing(monkeypatch):
    process = Mock()
    monkeypatch.setattr(quality.subprocess, "Popen", process)
    monkeypatch.setattr(quality, "_spawn_pdf_structure_worker", lambda _timeout: None)
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    report = quality.review_pdf(b"%PDF-test", {"source_sha256": sha256(b"source").hexdigest()}, "source")
    assert report["status"] == "unavailable" and report["warnings"]
    assert all(value == "unavailable" for value in report["checks"].values())
    process.assert_not_called()
    monkeypatch.setattr(quality.shutil, "which", lambda tool: "/usr/bin/" + tool)
    report = quality.review_pdf(b"%PDF-test", {"source_sha256": "0" * 64}, "source")
    assert report["status"] == "unavailable"
    process.assert_not_called()


def test_untrusted_warning_text_is_not_a_durable_report():
    with pytest.raises(ValidationError):
        quality.PDFQualityReport(status="checked", pdf_sha256="0" * 64, source_sha256="1" * 64,
                                 warnings=["provider key or arbitrary diagnostics"])


@pytest.mark.parametrize("behavior", ["silent", "oversized", "watchdog_start_failure"])
def test_actual_inspection_children_are_killed_reaped_and_closed(monkeypatch, behavior):
    real_popen = subprocess.Popen
    children = []
    script = "import time; time.sleep(30)"
    if behavior == "oversized":
        script = "import sys,time; sys.stdout.buffer.write(b'x' * (20 * 1024 * 1024)); sys.stdout.flush(); time.sleep(30)"

    def child(_arguments, **kwargs):
        process = real_popen([sys.executable, "-c", script], **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(quality.shutil, "which", lambda tool: tool)
    monkeypatch.setattr(quality.subprocess, "Popen", child)
    monkeypatch.setattr(quality, "_PDF_PARSE_SECONDS", 0.15)
    if behavior == "watchdog_start_failure":
        def fail(_self):
            raise RuntimeError("monitor unavailable")
        monkeypatch.setattr(quality.ProcessWatchdog, "start", fail)
    started = time.monotonic()
    report = quality.review_pdf(b"%PDF-test", {"source_sha256": sha256(b"source").hexdigest()}, "source", timeout=.2)
    assert report["status"] == "unavailable"
    # One timed-out Poppler check plus one bounded structure parser child.
    assert len(children) == 2
    assert all(child.poll() is not None for child in children)
    assert all(child.stdout.closed for child in children)
    assert time.monotonic() - started < 6  # actual thirty-second child cannot survive the bounded inspection


@pytest.mark.parametrize("changed", [None, "pdf_sha256", "source_sha256"])
def test_durable_review_cannot_attach_to_different_artifact(changed):
    from app.workers.finalization_arbiter import bounded_result_payload

    artifact = {"artifact_id": "a" * 64, "source_sha256": "b" * 64,
                "render_source_sha256": "b" * 64, "pdf_sha256": "c" * 64,
                "settings_sha256": "d" * 64, "pdf_size": 123, "owner_epoch": 1,
                "branch": "candidate", "compiler": "pdflatex", "preview_url": "/download/job/preview"}
    report = quality.PDFQualityReport(status="checked", pdf_sha256="c" * 64,
                                     source_sha256="b" * 64, warnings=[]).model_dump()
    if changed:
        report[changed] = "e" * 64
    result = bounded_result_payload("job", {"success": True, "artifact": artifact, "pdf_quality": report})
    assert ("pdf_quality" in result) is (changed is None)


DOCUMENT_MARKER_TEXT = "DOCUMENT_MARKER_2149"


def _minimal_pdf(catalog: bytes, objects: bytes = b"") -> bytes:
    return (
        b"%PDF-1.7\n"
        b"1 0 obj\n<< /Type /Catalog " + catalog + b" >>\nendobj\n"
        + objects
        + b"trailer\n<< /Root 1 0 R >>\n%%EOF\n"
    )


def _classic_pdf(catalog: bytes, objects: bytes = b"", *, size: int = 2) -> bytes:
    """Build a valid classic-xref PDF so xref resolution (not regex) is tested."""

    body = bytearray(b"%PDF-1.4\n")
    offsets = {}
    offsets[1] = len(body)
    body += b"1 0 obj\n<< /Type /Catalog " + catalog + b" >>\nendobj\n"
    if objects:
        offsets[2] = len(body)
        body += objects
    xref_pos = len(body)
    body += f"xref\n0 {size}\n".encode()
    body += b"0000000000 65535 f \n"
    for object_id in range(1, size):
        offset = offsets.get(object_id, 0)
        body += f"{offset:010d} 00000 n \n".encode()
    body += f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
    return bytes(body)


def _object_stream_pdf(entries: list[tuple[int, bytes]]) -> bytes:
    """Build a PDF 1.5 with compressed objects + a compressed xref stream."""

    header = bytearray()
    body = bytearray()
    for object_id, data in entries:
        header += f"{object_id} {len(body)} ".encode()
        body += data + b" "
    first = len(header)
    compressed = zlib.compress(bytes(header) + bytes(body))
    output = bytearray(b"%PDF-1.5\n")
    max_object = max(object_id for object_id, _ in entries)
    stream_object = max_object + 1
    xref_object = max_object + 2
    offsets = {stream_object: len(output)}
    output += (
        f"{stream_object} 0 obj\n<< /Type /ObjStm /N {len(entries)} /First {first} "
        f"/Filter /FlateDecode /Length {len(compressed)} >>\nstream\n"
    ).encode()
    output += compressed + b"\nendstream\nendobj\n"
    offsets[xref_object] = len(output)
    size = xref_object + 1
    index_by_object = {object_id: index for index, (object_id, _) in enumerate(entries)}
    xref_entries = bytearray()
    for object_id in range(size):
        if object_id in index_by_object:
            xref_entries += bytes([2]) + stream_object.to_bytes(4, "big") + bytes([index_by_object[object_id]])
        elif object_id in offsets:
            xref_entries += bytes([1]) + offsets[object_id].to_bytes(4, "big") + bytes([0])
        else:
            xref_entries += bytes([0]) + (0).to_bytes(4, "big") + bytes([0])
    compressed_xref = zlib.compress(bytes(xref_entries))
    output += (
        f"{xref_object} 0 obj\n<< /Type /XRef /Size {size} /W [1 4 1] /Root 1 0 R "
        f"/Filter /FlateDecode /Length {len(compressed_xref)} >>\nstream\n"
    ).encode()
    output += compressed_xref + b"\nendstream\nendobj\n"
    output += f"startxref\n{offsets[xref_object]}\n%%EOF\n".encode()
    return bytes(output)


TAGGED_PDF = _minimal_pdf(
    b"/MarkInfo << /Marked true >> /StructTreeRoot 2 0 R /Lang (en-US) ",
    b"2 0 obj\n<< /Type /StructTreeRoot >>\nendobj\n",
)
UNTAGGED_PDF = _minimal_pdf(b"")
MALFORMED_PDF = b"%PDF-1.7\nthis is not a parseable pdf catalog\n"


def test_tagged_fixture_reports_catalog_markers_and_language(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    report = quality.inspect_pdf_accessibility(
        TAGGED_PDF,
        compiler="pdflatex",
        compiler_version="3.14159265",
        engine_fingerprint="oci:sha256:abc",
    )
    assert report["schema_version"] == 1
    assert report["tagged"] == "yes"
    assert report["structure_tree"] == "present"
    assert report["language"] == "en-US"
    assert report["validator"] == "none"
    assert report["pdfua_status"] == "not_validated"
    assert report["failure_reason"] is None
    assert report["compiler"] == "pdflatex"
    assert report["compiler_version"] == "3.14159265"
    assert report["engine_fingerprint"] == "oci:sha256:abc"


def test_untagged_fixture_is_no_and_missing_never_unknown(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    report = quality.inspect_pdf_accessibility(UNTAGGED_PDF, compiler="xelatex")
    assert report["tagged"] == "no"
    assert report["structure_tree"] == "missing"
    assert report["language"] is None
    assert report["pdfua_status"] == "not_validated"
    assert report["validator"] == "none"
    assert report["failure_reason"] == "untagged_pdf"
    assert report["compiler"] == "xelatex"


def test_indirect_markinfo_hex_language_and_utf16_language_are_parsed(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    hex_language_pdf = _minimal_pdf(
        b"/MarkInfo 3 0 R /StructTreeRoot << /Type /StructTreeRoot >> /Lang <656E2D5553> ",
        b"3 0 obj\n<< /Marked true >>\nendobj\n",
    )
    report = quality.inspect_pdf_accessibility(hex_language_pdf)
    assert report["tagged"] == "yes"
    assert report["structure_tree"] == "present"
    assert report["language"] == "en-US"

    utf16_language_pdf = _minimal_pdf(
        b"/Lang <FEFF00640065002D00440045> "
    )
    report = quality.inspect_pdf_accessibility(utf16_language_pdf)
    assert report["language"] == "de-DE"

    marked_false_pdf = _minimal_pdf(b"/MarkInfo << /Marked false >> ")
    assert quality.inspect_pdf_accessibility(marked_false_pdf)["tagged"] == "no"


def test_document_controlled_language_is_normalized_and_never_echoed(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    for raw, expected in (
        (b"en-us", "en-US"),
        (b"en-JohnSmit", None),
        (b"en-GB-x-uk", None),
        (b"english_us", None),
        (b"zz", None),
        (b"en-ZZ", None),
    ):
        pdf = _minimal_pdf(b"/MarkInfo << /Marked true >> /Lang (" + raw + b") ")
        report = quality.inspect_pdf_accessibility(pdf)
        assert report["language"] == expected
        assert "JohnSmit" not in json.dumps(report)


def test_compressed_object_stream_catalog_is_parsed(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    pdf = _object_stream_pdf([
        (
            1,
            b"<< /Type /Catalog /MarkInfo << /Marked true >> "
            b"/StructTreeRoot 2 0 R /Lang (en-US) >>",
        ),
        (2, b"<< /Type /StructTreeRoot >>"),
    ])
    report = quality.inspect_pdf_accessibility(pdf)
    assert report["tagged"] == "yes"
    assert report["structure_tree"] == "present"
    assert report["language"] == "en-US"
    assert report["pdfua_status"] == "not_validated"


def test_incremental_update_uses_latest_revision_catalog(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    base = _classic_pdf(b"")
    old_xref = int(base.split(b"startxref\n")[-1].split(b"\n")[0])
    updated = bytearray(base)
    new_catalog_offset = len(updated)
    updated += (
        b"1 0 obj\n<< /Type /Catalog /MarkInfo << /Marked true >> "
        b"/StructTreeRoot 2 0 R /Lang (en-US) >>\nendobj\n"
    )
    new_tree_offset = len(updated)
    updated += b"2 0 obj\n<< /Type /StructTreeRoot >>\nendobj\n"
    new_xref = len(updated)
    updated += b"xref\n0 3\n0000000000 65535 f \n"
    updated += f"{new_catalog_offset:010d} 00000 n \n{new_tree_offset:010d} 00000 n \n".encode()
    updated += (
        f"trailer\n<< /Size 3 /Root 1 0 R /Prev {old_xref} >>\n"
        f"startxref\n{new_xref}\n%%EOF\n"
    ).encode()
    report = quality.inspect_pdf_accessibility(bytes(updated))
    assert report["tagged"] == "yes"
    assert report["structure_tree"] == "present"
    assert report["language"] == "en-US"


def test_large_catalog_arrays_are_not_capped(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    pairs = b"".join(
        f"(label-{index}) << /S /D /St {index + 1} >> ".encode() for index in range(40)
    )
    catalog = (
        b"/PageLabels << /Nums [" + pairs + b"] >> "
        b"/MarkInfo << /Marked true >> /StructTreeRoot << /Type /StructTreeRoot >> "
        b"/Lang (en-US) "
    )
    pdf = _classic_pdf(catalog)
    report = quality.inspect_pdf_accessibility(pdf)
    assert report["tagged"] == "yes"
    assert report["structure_tree"] == "present"
    assert report["language"] == "en-US"


def test_truncated_and_decompression_bomb_pdfs_are_unknown_not_failed(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    truncated = TAGGED_PDF[: TAGGED_PDF.index(b"StructTreeRoot")]
    report = quality.inspect_pdf_accessibility(truncated)
    assert report["tagged"] == "unknown"
    assert report["structure_tree"] == "unknown"
    assert report["pdfua_status"] == "unavailable"
    assert report["failure_reason"] == "structure_unparseable"

    bomb = zlib.compress(b"0" * (5 * 1024 * 1024))
    pdf = bytearray(b"%PDF-1.5\n")
    pdf += (
        b"1 0 obj\n<< /Type /ObjStm /N 1 /First 4 /Filter /FlateDecode /Length "
        + str(len(bomb)).encode()
        + b" >>\nstream\n"
        + bomb
        + b"\nendstream\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
    )
    started = time.monotonic()
    report = quality.inspect_pdf_accessibility(bytes(pdf))
    assert report["tagged"] == "unknown"
    assert report["failure_reason"] == "structure_unparseable"
    assert time.monotonic() - started < 3


def test_invalid_language_and_unresolved_markinfo_report_unknown_not_fail(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    invalid_language = _minimal_pdf(b"/MarkInfo << /Marked true >> /Lang (english_us) ")
    report = quality.inspect_pdf_accessibility(invalid_language)
    assert report["tagged"] == "yes"
    assert report["language"] is None
    assert report["failure_reason"] is None

    unresolved = _minimal_pdf(b"/MarkInfo 9 0 R ")
    report = quality.inspect_pdf_accessibility(unresolved)
    assert report["tagged"] == "unknown"
    assert report["structure_tree"] == "missing"
    assert report["failure_reason"] is None


def test_malformed_pdf_is_unknown_and_never_no_or_fail(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    report = quality.inspect_pdf_accessibility(MALFORMED_PDF)
    assert report["tagged"] == "unknown"
    assert report["structure_tree"] == "unknown"
    assert report["language"] is None
    assert report["pdfua_status"] == "unavailable"
    assert report["failure_reason"] == "structure_unparseable"
    assert report["tagged"] != "no"
    assert report["pdfua_status"] != "fail"


def test_dangling_struct_tree_root_is_unknown_not_present(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    dangling = _minimal_pdf(b"/MarkInfo << /Marked true >> /StructTreeRoot 9 0 R /Lang (en-US) ")
    report = quality.inspect_pdf_accessibility(dangling)
    assert report["tagged"] == "yes"
    assert report["structure_tree"] == "unknown"
    assert report["structure_tree"] != "present"
    assert report["language"] == "en-US"
    assert report["failure_reason"] is None

    structure = quality.inspect_pdf_structure(dangling)
    assert structure["parsed"] is True
    assert structure["structure_tree"] == "unknown"


def test_fallback_only_damaged_incremental_update_never_uses_stale_catalog(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    base = _minimal_pdf(b"")
    updated = base + (
        b"1 0 obj\n<< /Type /Catalog /MarkInfo << /Marked true >> "
        b"/StructTreeRoot 2 0 R /Lang (en-US) >>\nendobj\n"
        b"2 0 obj\n<< /Type /StructTreeRoot >>\nendobj\n"
        b"trailer\n<< /Size 3 /Root 1 0 R >>\n%%EOF\n"
    )
    report = quality.inspect_pdf_accessibility(updated)
    assert report["tagged"] == "yes"
    assert report["structure_tree"] == "present"
    assert report["language"] == "en-US"

    # The newest trailer is valid but its Root object is absent. Fallback must
    # not fall back to the earlier untagged trailer in the same file.
    damaged = base + b"trailer\n<< /Size 3 /Root 99 0 R >>\n%%EOF\n"
    report = quality.inspect_pdf_accessibility(damaged)
    assert report["tagged"] == "unknown"
    assert report["tagged"] != "no"
    assert report["structure_tree"] == "unknown"
    assert report["failure_reason"] == "structure_unparseable"


def _record_spawned_structure_workers(monkeypatch):
    real_spawn = quality._spawn_pdf_structure_worker
    records = []

    def recording_spawn(timeout):
        spawned = real_spawn(timeout)
        if spawned is not None:
            records.append(spawned)
        return spawned

    monkeypatch.setattr(quality, "_spawn_pdf_structure_worker", recording_spawn)
    return records


def _escape_heavy_catalog_pdf() -> bytes:
    escapes = b"\\n" * 524288  # 1 MiB of PDF string escapes
    return _minimal_pdf(
        b"/MarkInfo << /Marked true >> /StructTreeRoot 2 0 R /Lang (" + escapes + b") ",
        b"2 0 obj\n<< /Type /StructTreeRoot >>\nendobj\n",
    )


def _fallback_objstm_attack_pdf() -> bytes:
    catalog = (
        b"<< /Type /Catalog /MarkInfo << /Marked true >> "
        b"/StructTreeRoot 2 0 R /Lang (en-US) >>"
    )
    # Four compressed object streams bypass the old unmetered fallback parser
    # (about 17 KiB on disk, ~16 MiB / 8M tokens after decompression).
    payload = b"1 4 " + catalog + b" " + b"1 " * 2_000_000
    compressed = zlib.compress(payload, 9)
    output = bytearray(b"%PDF-1.5\n")
    for object_id in range(10, 14):
        output += (
            f"{object_id} 0 obj\n<< /Type /ObjStm /N 1 /First 4 "
            f"/Filter /FlateDecode /Length {len(compressed)} >>\nstream\n"
        ).encode()
        output += compressed + b"\nendstream\nendobj\n"
    output += b"trailer\n<< /Size 14 /Root 1 0 R >>\n%%EOF\n"
    if len(output) < 17 * 1024:
        padding = 17 * 1024 - len(output)
        output = bytearray(
            b"%PDF-1.5\n%" + b"p" * (padding - 2) + b"\n"
        ) + output[len(b"%PDF-1.5\n"):]
    return bytes(output)


def _assert_single_worker_reaped(records):
    assert len(records) == 1
    process = records[0]
    assert process.poll() is not None
    assert process.stdin is not None and process.stdin.closed
    assert process.stdout is not None and process.stdout.closed
    assert process.stderr is not None and process.stderr.closed
    assert multiprocessing.active_children() == []
    if os.name == "posix":
        with pytest.raises(ProcessLookupError):
            os.kill(process.pid, 0)


@pytest.mark.parametrize("pathological", [False, True])
def test_inspect_pdf_structure_works_from_daemonic_worker(monkeypatch, pathological):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    if pathological:
        monkeypatch.setattr(quality, "_PDF_PARSE_SECONDS", 0.15)
    records = _record_spawned_structure_workers(monkeypatch)
    multiprocessing_current = multiprocessing.current_process()
    multiprocessing_daemon = multiprocessing_current.daemon
    billiard_current = None
    billiard_daemon = None
    multiprocessing_current.daemon = True
    try:
        billiard = pytest.importorskip("billiard")
        billiard_current = billiard.current_process()
        billiard_daemon = billiard_current.daemon
        billiard_current.daemon = True
        started = time.monotonic()
        if pathological:
            report = quality.inspect_pdf_structure(_fallback_objstm_attack_pdf())
        else:
            report = quality.inspect_pdf_structure(TAGGED_PDF)
        elapsed = time.monotonic() - started
    finally:
        multiprocessing_current.daemon = multiprocessing_daemon
        if billiard_current is not None and billiard_daemon is not None:
            billiard_current.daemon = billiard_daemon
    assert elapsed < 4
    if pathological:
        assert report == {
            "parsed": False,
            "tagged": "unknown",
            "structure_tree": "unknown",
            "language": None,
        }
    else:
        assert report == {
            "parsed": True,
            "tagged": "yes",
            "structure_tree": "present",
            "language": "en-US",
        }
    _assert_single_worker_reaped(records)


@pytest.mark.parametrize("failure_mode", ["spawn_assertion", "popen_assertion"])
def test_parser_spawn_failure_degrades_unknown_without_breaking_review(monkeypatch, failure_mode):
    if failure_mode == "spawn_assertion":
        def broken_spawn(_timeout):
            raise AssertionError("daemonic processes are not allowed to have children")

        monkeypatch.setattr(quality, "_spawn_pdf_structure_worker", broken_spawn)
    else:
        def broken_popen(_arguments, **_kwargs):
            raise AssertionError("daemonic processes are not allowed to have children")

        monkeypatch.setattr(quality.subprocess, "Popen", broken_popen)
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    structure = quality.inspect_pdf_structure(TAGGED_PDF)
    assert structure == {
        "parsed": False,
        "tagged": "unknown",
        "structure_tree": "unknown",
        "language": None,
    }


def test_review_pdf_stays_safe_when_structure_parser_spawn_fails(monkeypatch):
    def broken_spawn(_timeout):
        raise AssertionError("daemonic processes are not allowed to have children")

    monkeypatch.setattr(quality, "_spawn_pdf_structure_worker", broken_spawn)
    monkeypatch.setattr(
        quality.shutil,
        "which",
        lambda tool: "/usr/bin/" + tool if tool in ("pdftotext", "pdffonts", "pdfinfo") else None,
    )

    def fake_run(arguments, deadline, limit):
        executable = str(arguments[0]).rsplit("/", 1)[-1]
        if executable == "pdftotext":
            return 0, xml()
        if executable == "pdffonts":
            return 0, b"font Type1 yes yes yes 0 0\n"
        if executable == "pdfinfo":
            return 0, b"Title: fixture\n"
        raise AssertionError(arguments)

    monkeypatch.setattr(quality, "_run_bounded_command", fake_run)
    report = quality.review_pdf(
        TAGGED_PDF,
        {"source_sha256": sha256(b"source").hexdigest()},
        "source",
    )
    assert report["status"] == "checked"
    assert report["accessibility"]["tagged"] == "unknown"
    assert report["accessibility"]["structure_tree"] == "unknown"
    assert report["accessibility"]["failure_reason"] == "structure_unparseable"


def test_escape_heavy_catalog_string_is_bounded_unknown_and_reaped(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    monkeypatch.setattr(quality, "_PDF_PARSE_SECONDS", 0.15)
    records = _record_spawned_structure_workers(monkeypatch)
    pdf = _escape_heavy_catalog_pdf()
    started = time.monotonic()
    report = quality.inspect_pdf_accessibility(pdf)
    elapsed = time.monotonic() - started
    assert elapsed < 4
    assert report["tagged"] == "unknown"
    assert report["structure_tree"] == "unknown"
    assert report["pdfua_status"] == "unavailable"
    assert report["failure_reason"] == "structure_unparseable"
    _assert_single_worker_reaped(records)


def test_fallback_objstm_attack_is_bounded_unknown_and_reaped(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    records = _record_spawned_structure_workers(monkeypatch)
    pdf = _fallback_objstm_attack_pdf()
    assert 16 * 1024 < len(pdf) < 18 * 1024
    started = time.monotonic()
    report = quality.inspect_pdf_accessibility(pdf)
    elapsed = time.monotonic() - started
    assert elapsed < 4
    assert report["tagged"] == "unknown"
    assert report["structure_tree"] == "unknown"
    assert report["pdfua_status"] == "unavailable"
    assert report["failure_reason"] == "structure_unparseable"
    _assert_single_worker_reaped(records)


def _mock_verapdf(monkeypatch, outcome):
    calls = []
    monkeypatch.setattr(
        quality.shutil,
        "which",
        lambda tool: "/usr/bin/verapdf" if tool == "verapdf" else None,
    )

    def fake_run(arguments, deadline, limit):
        calls.append(arguments)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(quality, "_run_bounded_command", fake_run)
    return calls


def test_verapdf_pass_uses_version_probe_and_persisted_validator_evidence(monkeypatch):
    calls = _mock_verapdf(monkeypatch, (0, b"veraPDF 1.26.2\nValidation Profile: PDF/UA-1\nPASS\n"))
    report = quality.inspect_pdf_accessibility(TAGGED_PDF)
    assert report["pdfua_status"] == "pass"
    assert report["validator"] == "verapdf"
    assert report["validator_version"] == "1.26.2"
    assert report["validator_flavour"] == "ua1"
    assert report["failure_reason"] is None
    assert calls and calls[0][0].endswith("verapdf")
    assert "--version" in calls[0]
    validation = [call for call in calls if "--flavour" in call]
    assert validation and validation[0][0].endswith("verapdf")
    assert "ua1" in validation[0]
    assert validation[0][-1].endswith("document.pdf")


def test_verapdf_ua2_flavour_is_explicit_and_persisted(monkeypatch):
    calls = _mock_verapdf(monkeypatch, (0, b"veraPDF 1.30.0\nValidation Profile: PDF/UA-2\nPASS\n"))
    report = quality.inspect_pdf_accessibility(
        TAGGED_PDF,
        flavour="ua2",
        tagging_status="applied",
    )
    validation = [call for call in calls if "--flavour" in call]
    assert validation and validation[0][validation[0].index("--flavour") + 1] == "ua2"
    assert report["validator_flavour"] == "ua2"
    assert report["tagging_status"] == "applied"
    assert report["pdfua_status"] == "pass"


def test_verapdf_flavour_requires_verapdf_evidence(monkeypatch):
    _mock_verapdf(monkeypatch, (0, b"veraPDF 1.30.0\nPASS\n"))
    report = quality.inspect_pdf_accessibility(TAGGED_PDF, flavour="ua2", check_validator=False)
    assert report["validator"] == "none"
    assert report["validator_flavour"] is None
    _mock_verapdf(monkeypatch, (2, b"boom"))
    report = quality.inspect_pdf_accessibility(TAGGED_PDF, flavour="ua2")
    assert report["validator"] == "verapdf"
    assert report["validator_flavour"] == "ua2"
    assert report["pdfua_status"] == "unavailable"


def test_verapdf_version_probe_is_separate_from_text_sparse_pass_output(monkeypatch):
    calls = []
    monkeypatch.setattr(
        quality.shutil, "which", lambda tool: "/usr/bin/verapdf" if tool == "verapdf" else None
    )

    def fake_run(arguments, deadline, limit):
        calls.append(arguments)
        if "--version" in arguments:
            return 0, b"veraPDF 1.26.2\n"
        return 0, b"PASS\n"

    monkeypatch.setattr(quality, "_run_bounded_command", fake_run)
    report = quality.inspect_pdf_accessibility(TAGGED_PDF)
    assert report["pdfua_status"] == "pass"
    assert report["validator_version"] == "1.26.2"


def test_verapdf_version_is_null_when_probe_and_output_omit_it(monkeypatch):
    monkeypatch.setattr(
        quality.shutil, "which", lambda tool: "/usr/bin/verapdf" if tool == "verapdf" else None
    )

    def fake_run(arguments, deadline, limit):
        if "--version" in arguments:
            return 1, b""
        return 0, b"PASS\n"

    monkeypatch.setattr(quality, "_run_bounded_command", fake_run)
    report = quality.inspect_pdf_accessibility(TAGGED_PDF)
    assert report["pdfua_status"] == "pass"
    assert report["validator_version"] is None


def test_verapdf_fail_is_reported_as_fail_with_allowlisted_reason(monkeypatch):
    _mock_verapdf(monkeypatch, (1, b"veraPDF 1.26.2\nFAIL\n"))
    report = quality.inspect_pdf_accessibility(TAGGED_PDF)
    assert report["pdfua_status"] == "fail"
    assert report["validator"] == "verapdf"
    assert report["failure_reason"] == "verapdf_failed"


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        ((2, b"boom"), "verapdf_unavailable"),
        (TimeoutError("deadline"), "verapdf_timeout"),
        (OSError("missing binary"), "verapdf_unavailable"),
    ],
)
def test_verapdf_execution_failure_is_unavailable_never_pass(monkeypatch, outcome, reason):
    _mock_verapdf(monkeypatch, outcome)
    report = quality.inspect_pdf_accessibility(TAGGED_PDF)
    assert report["pdfua_status"] == "unavailable"
    assert report["validator"] == "verapdf"
    assert report["failure_reason"] == reason
    assert report["pdfua_status"] != "pass"


def test_watchdog_timeout_raises_timeout_error_not_generic_failure(monkeypatch):
    real_popen = subprocess.Popen
    children = []

    def child(_arguments, **kwargs):
        process = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(quality.subprocess, "Popen", child)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        quality._run_bounded_command(["verapdf"], time.monotonic() + 0.2, 1024)
    assert time.monotonic() - started < 5
    assert len(children) == 1 and children[0].poll() is not None


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group semantics")
def test_verapdf_timeout_kills_process_group_holding_stdout(monkeypatch, tmp_path):
    child_pid_file = tmp_path / "grandchild.pid"
    script = (
        "import pathlib, subprocess, sys, time\n"
        "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(grandchild.pid))\n"
        "time.sleep(30)\n"
    )
    real_popen = subprocess.Popen
    children = []

    def child(_arguments, **kwargs):
        process = real_popen([sys.executable, "-c", script], **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(quality.subprocess, "Popen", child)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        quality._run_bounded_command(["verapdf"], time.monotonic() + 0.3, 1024)
    assert time.monotonic() - started < 5
    assert len(children) == 1 and children[0].poll() is not None
    assert child_pid_file.is_file()
    grandchild_pid = int(child_pid_file.read_text())
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(grandchild_pid, 0)


def test_compiler_version_log_probe_and_honesty(monkeypatch, tmp_path):
    banner = (
        "This is pdfTeX, Version 3.141592653-2.6-1.40.25 (TeX Live 2023) "
        "(preloaded format=pdflatex)\n"
    )
    assert tool_identity.compiler_version_from_log_text(banner) == "3.141592653-2.6-1.40.25"
    assert tool_identity.compiler_version_from_log_text("no banner here") is None
    log_path = tmp_path / "resume.log"
    log_path.write_text("This is LuaHBTeX, Version 1.17.0 (TeX Live 2023)\n", encoding="utf-8")
    assert (
        tool_identity.resolve_compiler_version("lualatex", log_path=log_path) == "1.17.0"
    )
    assert (
        tool_identity.compiler_version_from_probe_output(
            b"pdfTeX 3.141592653-2.6-1.40.25 (TeX Live 2023)\n"
        )
        == "3.141592653-2.6-1.40.25"
    )
    assert tool_identity.compiler_version_from_probe_output(b"unknown\n") is None
    monkeypatch.setattr(tool_identity.shutil, "which", lambda _: None)
    assert tool_identity.resolve_compiler_version("pdflatex", allow_probe=True) is None
    monkeypatch.setattr(tool_identity.shutil, "which", lambda _: "/usr/bin/pdflatex")
    completed = SimpleNamespace(returncode=0, stdout=b"pdfTeX 3.141592653 (TeX Live 2023)\n")
    monkeypatch.setattr(tool_identity.subprocess, "run", lambda *_, **__: completed)
    assert (
        tool_identity.resolve_compiler_version("pdflatex", allow_probe=True)
        == "3.141592653"
    )
    assert (
        tool_identity.resolve_compiler_version(
            "pdflatex", trusted_format_profile={"compiler_version": "9.9.9"}, allow_probe=False
        )
        == "9.9.9"
    )


def test_unvalidated_pass_claim_and_extra_fields_are_rejected():
    with pytest.raises(ValidationError):
        quality.PDFAccessibilityReport(pdfua_status="pass", validator="none")
    with pytest.raises(ValidationError):
        quality.PDFAccessibilityReport(pdfua_status="fail", validator="none")
    with pytest.raises(ValidationError):
        quality.PDFAccessibilityReport(language="not a valid language tag")
    with pytest.raises(ValidationError):
        quality.PDFAccessibilityReport(failure_reason="raw validator output")
    with pytest.raises(ValidationError):
        quality.PDFQualityReport(
            status="checked",
            pdf_sha256="0" * 64,
            source_sha256="1" * 64,
            accessibility={
                "tagged": "yes",
                "pdfua_status": "pass",
                "validator": "verapdf",
                "document_text": DOCUMENT_MARKER_TEXT,
            },
        )


def test_accessibility_report_tagging_fields_default_and_validate():
    default = quality.PDFAccessibilityReport()
    assert default.tagging_status == "not_requested"
    assert default.tagging_fallback_reason is None
    assert default.validator_flavour is None

    applied = quality.PDFAccessibilityReport(
        tagged="yes",
        structure_tree="present",
        tagging_status="applied",
    )
    assert applied.tagging_status == "applied"
    with pytest.raises(ValidationError):
        quality.PDFAccessibilityReport(tagging_status="applied", tagged="no", structure_tree="missing")
    with pytest.raises(ValidationError):
        quality.PDFAccessibilityReport(tagging_status="applied", tagged="unknown", structure_tree="unknown")
    with pytest.raises(ValidationError):
        quality.PDFAccessibilityReport(
            tagged="yes",
            structure_tree="present",
            tagging_status="applied",
            tagging_fallback_reason="feature_disabled",
        )

    fallback = quality.PDFAccessibilityReport(
        tagging_status="fallback",
        tagging_fallback_reason="feature_disabled",
    )
    assert fallback.tagging_status == "fallback"
    with pytest.raises(ValidationError):
        quality.PDFAccessibilityReport(tagging_status="fallback")
    with pytest.raises(ValidationError):
        quality.PDFAccessibilityReport(
            tagging_status="fallback",
            tagging_fallback_reason="raw document output",
        )
    with pytest.raises(ValidationError):
        quality.PDFAccessibilityReport(
            tagging_status="not_requested",
            tagging_fallback_reason="feature_disabled",
        )

    assert quality.PDFAccessibilityReport(
        validator="verapdf",
        validator_flavour="ua2",
    ).validator_flavour == "ua2"
    with pytest.raises(ValidationError):
        quality.PDFAccessibilityReport(validator_flavour="ua2")
    with pytest.raises(ValidationError):
        quality.PDFAccessibilityReport(validator="verapdf", validator_flavour="ua3")


def test_inspect_pdf_accessibility_fails_closed_on_tagging_claims(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    applied = quality.inspect_pdf_accessibility(
        TAGGED_PDF,
        tagging_status="applied",
    )
    assert applied["tagging_status"] == "applied"
    assert applied["tagging_fallback_reason"] is None
    assert applied["validator_flavour"] is None

    untagged = quality.inspect_pdf_accessibility(
        UNTAGGED_PDF,
        tagging_status="applied",
    )
    assert untagged["tagging_status"] == "fallback"
    assert untagged["tagging_fallback_reason"] == "untagged_output"

    disabled = quality.inspect_pdf_accessibility(
        UNTAGGED_PDF,
        tagging_status="fallback",
        tagging_fallback_reason="feature_disabled",
    )
    assert disabled["tagging_status"] == "fallback"
    assert disabled["tagging_fallback_reason"] == "feature_disabled"

    missing_reason = quality.inspect_pdf_accessibility(
        UNTAGGED_PDF,
        tagging_status="fallback",
    )
    assert missing_reason["tagging_status"] == "fallback"
    assert missing_reason["tagging_fallback_reason"] == "verification_failed"


def test_review_pdf_forwards_flavour_and_tagging_metadata(monkeypatch):
    source = "source"
    document = {"source_sha256": sha256(b"source").hexdigest()}
    monkeypatch.setattr(quality.shutil, "which", lambda tool: "/usr/bin/" + tool)
    calls = []

    def fake_run(arguments, deadline, limit):
        calls.append(arguments)
        executable = str(arguments[0]).rsplit("/", 1)[-1]
        if executable == "pdftotext":
            return 0, xml()
        if executable == "pdffonts":
            return 0, b"font Type1 yes yes yes 0 0\n"
        if executable == "pdfinfo":
            return 0, b"Title: fixture\n"
        if executable == "verapdf":
            if "--version" in arguments:
                return 0, b"veraPDF 1.30.0\n"
            return 0, b"PASS\n"
        raise AssertionError(arguments)

    monkeypatch.setattr(quality, "_run_bounded_command", fake_run)
    report = quality.review_pdf(
        TAGGED_PDF,
        document,
        source,
        flavour="ua2",
        tagging_status="applied",
    )
    assert report["status"] == "checked"
    accessibility = report["accessibility"]
    assert accessibility["tagging_status"] == "applied"
    assert accessibility["validator_flavour"] == "ua2"
    assert accessibility["pdfua_status"] == "pass"
    validation = [call for call in calls if "--flavour" in call]
    assert validation and "ua2" in validation[0]


def test_accessibility_report_never_contains_document_content(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    pdf = _minimal_pdf(
        b"/MarkInfo << /Marked true >> /StructTreeRoot 2 0 R /Lang (en-US) ",
        (
            b"2 0 obj\n<< /Length 64 >>\nstream\nBT ("
            + DOCUMENT_MARKER_TEXT.encode()
            + b") Tj ET\nendstream\nendobj\n"
        ),
    )
    report = quality.inspect_pdf_accessibility(pdf, compiler="pdflatex")
    serialized = json.dumps(report)
    assert DOCUMENT_MARKER_TEXT not in serialized
    assert "document_text" not in report
    assert "pdf_sha256" not in report and "source_sha256" not in report
    assert set(report) == {
        "schema_version",
        "tagged",
        "structure_tree",
        "pdfua_status",
        "validator",
        "validator_version",
        "language",
        "failure_reason",
        "tagging_status",
        "tagging_fallback_reason",
        "validator_flavour",
        "compiler",
        "compiler_version",
        "engine_fingerprint",
    }


def test_review_pdf_persists_compiler_identity_and_runs_optional_validator(monkeypatch):
    source = "source"
    document = {"source_sha256": sha256(b"source").hexdigest()}
    monkeypatch.setattr(quality.shutil, "which", lambda tool: "/usr/bin/" + tool)
    calls = []
    marked_fixture_pdf = TAGGED_PDF + b"% " + DOCUMENT_MARKER_TEXT.encode() + b"\n"

    def fake_run(arguments, deadline, limit):
        calls.append(arguments)
        executable = str(arguments[0]).rsplit("/", 1)[-1]
        if executable == "pdftotext":
            return 0, xml()
        if executable == "pdffonts":
            return 0, b"font Type1 yes yes yes 0 0\n"
        if executable == "pdfinfo":
            return 0, b"Title: fixture\n"
        if executable == "verapdf":
            return 0, b"veraPDF 1.26.2\nValidation Profile: PDF/UA-1\nPASS\n"
        raise AssertionError(arguments)

    monkeypatch.setattr(quality, "_run_bounded_command", fake_run)
    report = quality.review_pdf(
        marked_fixture_pdf,
        document,
        source,
        compiler="pdflatex",
        compiler_version="3.14159265",
        engine_fingerprint="oci:sha256:abc",
    )
    assert report["status"] == "checked"
    assert report["accessibility"]["tagged"] == "yes"
    assert report["accessibility"]["pdfua_status"] == "pass"
    assert report["accessibility"]["validator"] == "verapdf"
    assert report["accessibility"]["compiler"] == "pdflatex"
    assert report["accessibility"]["compiler_version"] == "3.14159265"
    assert report["accessibility"]["engine_fingerprint"] == "oci:sha256:abc"
    assert any(str(call[0]).endswith("verapdf") for call in calls)
    assert DOCUMENT_MARKER_TEXT not in json.dumps(report["accessibility"])


def test_review_pdf_parses_structure_once_on_success_and_failure(monkeypatch):
    source = "source"
    document = {"source_sha256": sha256(b"source").hexdigest()}
    monkeypatch.setattr(quality.shutil, "which", lambda tool: "/usr/bin/" + tool)
    real_inspect = quality.inspect_pdf_structure
    calls = []

    def counted_inspect(pdf):
        calls.append(len(pdf))
        return real_inspect(pdf)

    monkeypatch.setattr(quality, "inspect_pdf_structure", counted_inspect)

    def fake_run(arguments, deadline, limit):
        executable = str(arguments[0]).rsplit("/", 1)[-1]
        if executable == "pdftotext":
            return 0, xml()
        if executable == "pdffonts":
            return 0, b"font Type1 yes yes yes 0 0\n"
        if executable == "pdfinfo":
            return 0, b"Title: fixture\n"
        if executable == "verapdf":
            if "--version" in arguments:
                return 0, b"veraPDF 1.26.2\n"
            return 0, b"PASS\n"
        raise AssertionError(arguments)

    monkeypatch.setattr(quality, "_run_bounded_command", fake_run)
    report = quality.review_pdf(TAGGED_PDF, document, source)
    assert report["status"] == "checked"
    assert calls == [len(TAGGED_PDF)]
    calls.clear()
    monkeypatch.setattr(quality.shutil, "which", lambda tool: None)
    report = quality.review_pdf(TAGGED_PDF, document, source)
    assert report["status"] == "unavailable"
    assert calls == [len(TAGGED_PDF)]


def test_review_pdf_unavailable_keeps_compiler_identity_and_unknown_distinct(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda tool: None)
    report = quality.review_pdf(
        MALFORMED_PDF,
        {"source_sha256": sha256(b"source").hexdigest()},
        "source",
        compiler="xelatex",
        compiler_version="3.14",
        engine_fingerprint="oci:abc",
    )
    assert report["status"] == "unavailable"
    accessibility = report["accessibility"]
    assert accessibility["tagged"] == "unknown"
    assert accessibility["pdfua_status"] == "unavailable"
    assert accessibility["failure_reason"] == "structure_unparseable"
    assert accessibility["compiler"] == "xelatex"
    assert accessibility["compiler_version"] == "3.14"
    assert accessibility["engine_fingerprint"] == "oci:abc"
