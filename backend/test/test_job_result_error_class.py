"""Failed job results expose a bounded compile-error class (#2315)."""

from app.api.job_routes import _terminal_error_fields


def test_legacy_latex_failure_payload_gets_an_error_class():
    fields = _terminal_error_fields(
        {
            "success": False,
            "error": "pdflatex exited with code 1",
            "latex_error_line": "! Undefined control sequence.",
        }
    )

    assert fields["error_class"] is not None
    assert fields["error_class"] in {"engine", "syntax", "unknown"}
    assert fields["error_message"] == "! Undefined control sequence."


def test_timeout_payload_gets_timeout_class():
    fields = _terminal_error_fields({"success": False, "error": "compile_timeout"})

    assert fields["error_class"] == "timeout"


def test_storage_payload_gets_storage_class():
    fields = _terminal_error_fields(
        {"success": False, "error": "Compiled PDF could not be durably stored"}
    )

    assert fields["error_class"] == "storage"


def test_missing_package_payload_gets_missing_package_class():
    fields = _terminal_error_fields(
        {"success": False, "error": "File `moderncv.cls' not found."}
    )

    assert fields["error_class"] == "missing_package"


def test_known_error_code_keeps_its_class():
    fields = _terminal_error_fields(
        {"success": False, "error": "pdflatex failed", "error_code": "latex_error"}
    )

    assert fields["error_code"] == "latex_error"
    assert fields["error_class"] == "engine"
