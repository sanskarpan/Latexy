"""Render benchmarks report actual TeX phases and end-to-end wall spans."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "docs/audits/resume-engine/render-pipeline-managed-lua-onepass-2026-10-08.json"


def _load_benchmark_module():
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    sys.path.insert(0, str(scripts))
    try:
        import benchmark_render_pipeline

        return benchmark_render_pipeline
    finally:
        sys.path.remove(str(scripts))


class _FakeSession:
    def __init__(self):
        self.rows = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def add(self, row):
        self.rows.append(row)

    async def flush(self):
        return None

    async def commit(self):
        return None

    async def execute(self, statement):
        return None


class _FakeEngine:
    async def dispose(self):
        return None


class _CompileResult:
    def __init__(self, payload):
        self.payload = payload

    def get(self):
        return dict(self.payload)


class _RedisStub:
    def set(self, *args, **kwargs):
        return True


def test_benchmark_reports_tex_phase_and_end_to_end_wall_spans(monkeypatch):
    benchmark = _load_benchmark_module()
    from app.core import compile_spans

    class CompileTask:
        apply_calls = 0

        def apply(self, *, kwargs, throw):
            assert throw is True
            CompileTask.apply_calls += 1
            fresh = "Measurement sequence" in kwargs["latex_content"]
            collector = compile_spans.CompileSpanCollector().bind()
            try:
                if fresh:
                    with compile_spans.span("pdflatex_pass", pass_number=1, returncode=0):
                        pass
                    compile_spans.bump("pdflatex_passes")
                else:
                    with compile_spans.span("cache_lookup", hit=True):
                        pass
            finally:
                collector.unbind()
            if fresh:
                benchmark.process_timing.record_phase("tex_process", 0.5)
            return _CompileResult({
                "success": True,
                "page_count": 1,
                "artifact": {"pdf_size": 4096},
                "compilation_time": 10.0 if fresh else 0,
            })

    monkeypatch.setattr(
        benchmark.settings,
        "DATABASE_URL",
        "postgresql+asyncpg://test:test@localhost/latexy_test",
    )
    monkeypatch.setattr(benchmark.settings, "REDIS_URL", "redis://localhost:6380/15")
    monkeypatch.setattr(benchmark, "create_async_engine", lambda *args, **kwargs: _FakeEngine())
    monkeypatch.setattr(benchmark, "async_sessionmaker", lambda *args, **kwargs: _FakeSession)
    monkeypatch.setattr(benchmark.event_publisher, "initialize_worker_redis", lambda *args, **kwargs: None)
    monkeypatch.setattr(benchmark.event_publisher, "get_worker_redis", lambda: _RedisStub())
    monkeypatch.setattr(benchmark.job_lifecycle, "begin_dispatch", lambda *args, **kwargs: True)
    monkeypatch.setattr(benchmark.job_lifecycle, "mark_dispatch_accepted", lambda *args, **kwargs: True)
    monkeypatch.setattr(benchmark.latex_worker, "compile_latex_task", CompileTask())

    report = asyncio.run(benchmark.benchmark(1, "unspecified", "hyperref", False, "pdflatex"))
    fresh = next(row for row in report["samples"] if row["condition"] == "fresh")
    cached = next(row for row in report["samples"] if row["condition"] == "exact_cache")

    assert CompileTask.apply_calls == 6
    assert fresh["compiler_seconds"] == 10.0
    assert fresh["tex_passes"] == 1
    assert fresh["elapsed_seconds"] > 0
    fresh_phases = {phase["phase"]: phase for phase in fresh["phases"]}
    assert {"pdflatex_pass", "tex_process"} <= set(fresh_phases)
    assert fresh_phases["tex_process"]["seconds"] == 0.5
    assert report["aggregates"]["fresh"]["wall"]["samples"] == 1
    assert report["aggregates"]["fresh"]["wall"]["p50_seconds"] > 0
    assert report["aggregates"]["fresh"]["phase_totals_per_job"]["tex_process"]["samples"] == 1
    assert report["aggregates"]["fresh"]["phase_totals_per_job"]["pdflatex_pass"]["samples"] == 1
    assert cached["compiler_seconds"] == 0
    assert cached["tex_passes"] == 0
    assert "cache_lookup" in report["aggregates"]["exact_cache"]["phase_totals_per_job"]


def test_checked_in_real_tex_benchmark_reports_tex_and_wall_spans():
    report = json.loads(EVIDENCE.read_text(encoding="utf-8"))
    fresh = [row for row in report["samples"] if row["condition"] == "fresh"]
    assert len(fresh) == report["aggregates"]["fresh"]["wall"]["samples"] == 30
    assert all(row["elapsed_seconds"] > 0 for row in fresh)
    assert all(row["tex_passes"] >= 1 for row in fresh)
    assert all(
        any(phase["phase"] == "tex_process" and phase["seconds"] > 0 for phase in row["phases"])
        for row in fresh
    )
    assert report["aggregates"]["fresh"]["phase_totals_per_job"]["tex_process"]["samples"] == 30
    assert "actual lualatex" in report["scope"]
