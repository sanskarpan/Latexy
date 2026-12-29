"""Exact-PDF diagnostics must expose clipping and never certify failed inspection."""
import json
import subprocess
import sys
import time
from hashlib import sha256
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from app.services.render_engine import quality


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
    if behavior == "watchdog_start_failure":
        def fail(_self):
            raise RuntimeError("monitor unavailable")
        monkeypatch.setattr(quality.ProcessWatchdog, "start", fail)
    started = time.monotonic()
    report = quality.review_pdf(b"%PDF-test", {"source_sha256": sha256(b"source").hexdigest()}, "source", timeout=.2)
    assert report["status"] == "unavailable"
    assert len(children) == 1 and children[0].poll() is not None and children[0].stdout.closed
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


SECRET_DOCUMENT_MARKER = "PRIVATE_DOCUMENT_MARKER_2149"


def _minimal_pdf(catalog: bytes, objects: bytes = b"") -> bytes:
    return (
        b"%PDF-1.7\n"
        b"1 0 obj\n<< /Type /Catalog " + catalog + b" >>\nendobj\n"
        + objects
        + b"trailer\n<< /Root 1 0 R >>\n%%EOF\n"
    )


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
        b"/Lang <FEFF0065006E002D00470042002D0078002D0075006B> "
    )
    report = quality.inspect_pdf_accessibility(utf16_language_pdf)
    assert report["language"] == "en-GB-x-uk"

    marked_false_pdf = _minimal_pdf(b"/MarkInfo << /Marked false >> ")
    assert quality.inspect_pdf_accessibility(marked_false_pdf)["tagged"] == "no"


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


def test_verapdf_pass_requires_persisted_validator_evidence(monkeypatch):
    calls = _mock_verapdf(monkeypatch, (0, b"veraPDF 1.26.2\nValidation Profile: PDF/UA-1\nPASS\n"))
    report = quality.inspect_pdf_accessibility(TAGGED_PDF)
    assert report["pdfua_status"] == "pass"
    assert report["validator"] == "verapdf"
    assert report["validator_version"] == "1.26.2"
    assert report["failure_reason"] is None
    assert calls and calls[0][0].endswith("verapdf")
    assert "--flavour" in calls[0] and "ua1" in calls[0]
    assert calls[0][-1].endswith("document.pdf")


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
                "document_text": SECRET_DOCUMENT_MARKER,
            },
        )


def test_accessibility_report_never_contains_document_content(monkeypatch):
    monkeypatch.setattr(quality.shutil, "which", lambda _: None)
    pdf = _minimal_pdf(
        b"/MarkInfo << /Marked true >> /StructTreeRoot 2 0 R /Lang (en-US) ",
        (
            b"2 0 obj\n<< /Length 64 >>\nstream\nBT ("
            + SECRET_DOCUMENT_MARKER.encode()
            + b") Tj ET\nendstream\nendobj\n"
        ),
    )
    report = quality.inspect_pdf_accessibility(pdf, compiler="pdflatex")
    serialized = json.dumps(report)
    assert SECRET_DOCUMENT_MARKER not in serialized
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
        "compiler",
        "compiler_version",
        "engine_fingerprint",
    }


def test_review_pdf_persists_compiler_identity_and_runs_optional_validator(monkeypatch):
    source = "source"
    document = {"source_sha256": sha256(b"source").hexdigest()}
    monkeypatch.setattr(quality.shutil, "which", lambda tool: "/usr/bin/" + tool)
    calls = []
    secret_pdf = TAGGED_PDF + b"% " + SECRET_DOCUMENT_MARKER.encode() + b"\n"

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
        secret_pdf,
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
    assert SECRET_DOCUMENT_MARKER not in json.dumps(report["accessibility"])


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
