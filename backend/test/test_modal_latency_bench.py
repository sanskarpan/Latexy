"""Contract tests for the standalone latency benchmark app."""
from __future__ import annotations

import json
import shutil

import pytest

pytest.importorskip("modal")

import modal_latency_bench as bench


def test_app_name_is_never_the_production_app():
    assert bench.APP_NAME.startswith("latexy-latency-bench-")
    assert bench.APP_NAME != "latexy-backend"
    assert not bench.APP_NAME.startswith("latexy-backend-")


def test_cpu_stat_parser_keeps_only_bounded_counters():
    parsed = bench._parse_cpu_stat(
        "usage_usec 1234\n"
        "user_usec 1000\n"
        "nr_periods 8\n"
        "nr_throttled 3\n"
        "throttled_usec 900\n"
        "not a counter line\n"
    )
    assert parsed == {
        "usage_usec": 1234,
        "nr_periods": 8,
        "nr_throttled": 3,
        "throttled_usec": 900,
    }


def test_percentile_reports_honest_nearest_rank_values():
    assert bench._percentile([], 0.95) is None
    assert bench._percentile([2.0], 0.95) == 2.0
    assert bench._percentile([1.0, 2.0, 3.0, 4.0], 0.5) == 2.5
    assert bench._percentile([1.0, 2.0, 3.0, 4.0], 0.95) == pytest.approx(3.85)


def test_representative_sources_are_one_and_ten_pages():
    assert bench._RESUME.count(r"\begin{document}") == 1
    assert bench._RESUME.count(r"\newpage") == 0
    assert bench._TEN_PAGE.count(r"\newpage") >= 10
    assert "jane.candidate@example.test" in bench._RESUME


def test_benchmark_never_imports_production_modal_app():
    source = (bench.__file__ or "")
    assert source
    with open(source, encoding="utf-8") as handle:
        text = handle.read()
    assert "from modal_app" not in text
    assert "import modal_app" not in text


@pytest.mark.skipif(shutil.which("pdflatex") is None, reason="pdflatex not installed")
def test_local_compile_measures_passes_and_pages():
    result = bench._compile_once("resume", 1)
    assert result["pass_count"] >= 1
    assert result["page_count"] == 1
    assert result["pdf_bytes"] and result["pdf_bytes"] > 0
    assert all(returncode == 0 for returncode in result["pass_returncodes"])
    json.dumps(result)
