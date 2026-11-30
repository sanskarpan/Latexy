"""Standalone Modal benchmark for compile latency and cgroup CPU throttling.

This app is intentionally NOT imported by ``modal_app.py`` and never deploys
or invokes the production ``latexy-backend`` app.  It compares Modal's default
resource request with an explicit 1.0 CPU / 2048 MiB request for a
representative one-page resume and a ten-page document, cold and warm.

Deploy only this file, e.g.::

    modal deploy backend/modal_latency_bench.py

Run it with::

    modal run backend/modal_latency_bench.py

Every sample records wall time, pdflatex pass count, page count, and cgroup v2
``cpu.stat`` counters (usage_usec, nr_throttled, throttled_usec).  Percentiles
are computed from the returned samples, and the printed table always includes
the honest sample size.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import modal

_BENCH_DATE = os.environ.get("LATEXY_BENCH_DATE", "20261130")
APP_NAME = os.environ.get(
    "LATEXY_BENCH_APP_NAME", f"latexy-latency-bench-{_BENCH_DATE}"
)
if APP_NAME == "latexy-backend" or APP_NAME.startswith("latexy-backend-"):
    raise RuntimeError("Benchmark app must use a non-production Modal app name")

app = modal.App(APP_NAME)

_image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install(
        "texlive-latex-base",
        "texlive-latex-recommended",
        "texlive-latex-extra",
        "texlive-fonts-recommended",
    )
    .env({"LATEXY_BENCH_APP": APP_NAME})
)

_RESUME = r"""
\documentclass[letterpaper,10pt]{article}
\usepackage[margin=0.6in]{geometry}
\usepackage[T1]{fontenc}
\usepackage{lmodern}
\usepackage{enumitem}
\usepackage{titlesec}
\usepackage{xcolor}
\usepackage{microtype}
\usepackage[hidelinks]{hyperref}
\setlist[itemize]{leftmargin=1.2em,itemsep=1pt,topsep=1pt}
\titleformat{\section}{\large\bfseries\uppercase}{}{0em}{}[\vspace{-2pt}\rule{\linewidth}{0.4pt}]
\titlespacing*{\section}{0pt}{6pt}{3pt}
\pagestyle{empty}
\begin{document}
\begin{center}
{\LARGE Jane Candidate}\\[2pt]
jane.candidate@example.test \(\cdot\) +1 555 0100 \(\cdot\) Seattle, WA\\
\href{https://example.test/portfolio}{example.test/portfolio}
\end{center}
\section{Experience}
\textbf{Staff Platform Engineer}, Example Corp \hfill 2021--Present
\begin{itemize}
\item Led a five-person platform team that cut median deploy time from 22 to 9 minutes.
\item Designed a multi-region event pipeline handling 40k requests per second at p99 under 120 ms.
\item Introduced cost attribution that reduced monthly cloud spend by 18\% without SLO regression.
\end{itemize}
\textbf{Senior Backend Engineer}, Sample Systems \hfill 2018--2021
\begin{itemize}
\item Rebuilt the billing ledger for exactly-once settlement across three payment providers.
\item Migrated 1.2 TB of customer records with zero downtime and a verified rollback path.
\end{itemize}
\section{Projects}
\textbf{Latex Bench} --- reproducible TeX performance harness with cgroup telemetry.\\
\textbf{Queue Lens} --- Redis stream observability for asynchronous job pipelines.
\section{Education}
B.S. Computer Science, Example University \hfill 2018
\section{Skills}
Python, TypeScript, PostgreSQL, Redis, Kubernetes, Terraform, observability, distributed systems.
\end{document}
"""

_TEN_PAGE = r"""
\documentclass[letterpaper,11pt]{article}
\usepackage[margin=0.9in]{geometry}
\usepackage[T1]{fontenc}
\usepackage{lmodern}
\usepackage{enumitem}
\usepackage{titlesec}
\usepackage{xcolor}
\usepackage{microtype}
\usepackage[hidelinks]{hyperref}
\setlist[itemize]{leftmargin=1.4em,itemsep=2pt,topsep=2pt}
\pagestyle{plain}
\begin{document}
\begin{center}
{\LARGE Ten Page Technical Document}\\[4pt]
Representative long-form compile workload for latency benchmarking.
\end{center}
""" + "".join(
    rf"""
\section{{Section {number}: Systems Notes}}
This section exercises headings, paragraphs, lists, references and page breaks.
The text is intentionally repetitive so the document produces a stable ten-page
PDF without external assets. It contains no personal or production data.
\begin{{itemize}}
\item Observation {number}.1: queueing, batching and backpressure interact.
\item Observation {number}.2: cgroup throttling changes tail latency.
\item Observation {number}.3: page-cache warmth changes first-pass cost.
\end{{itemize}}
\subsection{{Details}}
Paragraph {number} repeats enough prose to fill roughly one page. Reproducible
benchmarks separate CPU quota from filesystem warmth, and record both pass count
and per-pass wall time. The measurement must never include image pull time.
\newpage
"""
    for number in range(1, 11)
) + r"\end{document}"

_CASES = {"resume": _RESUME, "ten_page": _TEN_PAGE}
_RERUN = re.compile(
    r"Rerun to get|Label\(s\) may have changed|There were undefined references|rerunfilecheck.*Warning",
    re.IGNORECASE,
)
_PAGES = re.compile(r"Output written on .*?\((\d+) pages?", re.IGNORECASE)

_process_started_at = time.time()
_invocation_count = 0
_CACHE_ROOTS = (
    "/usr/share/texlive",
    "/usr/share/texmf",
    "/var/lib/texmf",
    "/usr/share/fonts",
)


def _evict_tex_page_cache() -> int:
    """Best-effort page-cache eviction for a cold-cache benchmark sample.

    ``posix_fadvise(POSIX_FADV_DONTNEED)`` drops clean pages for these files
    without requiring root or touching content. It can be a no-op on some
    sandboxes; the sample records ``cold_cache_evicted`` separately.
    """
    evicted = 0
    if not hasattr(os, "posix_fadvise"):
        return evicted
    for root in _CACHE_ROOTS:
        for directory, _, filenames in os.walk(root):
            for filename in filenames:
                path = os.path.join(directory, filename)
                try:
                    descriptor = os.open(path, os.O_RDONLY)
                except OSError:
                    continue
                try:
                    os.posix_fadvise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
                    evicted += 1
                except OSError:
                    pass
                finally:
                    os.close(descriptor)
    return evicted


def _parse_cpu_stat(text: str) -> dict[str, int]:
    """Parse cgroup ``cpu.stat`` counters into integers, ignoring unknown keys."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        key, raw = parts
        if key not in {"usage_usec", "nr_periods", "nr_throttled", "throttled_usec"}:
            continue
        try:
            values[key] = int(raw)
        except ValueError:
            continue
    return values


def _read_cpu_stat() -> dict[str, int]:
    for path in ("/sys/fs/cgroup/cpu.stat", "/sys/fs/cgroup/cpu/cpu.stat"):
        try:
            return _parse_cpu_stat(Path(path).read_text(encoding="utf-8"))
        except OSError:
            continue
    return {}


def _delta(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    return {
        key: max(0, after.get(key, 0) - before.get(key, 0))
        for key in ("usage_usec", "nr_throttled", "throttled_usec")
    }


def _compile_once(case: str, run_number: int, *, cold: bool = False) -> dict[str, Any]:
    source = _CASES[case]
    global _invocation_count
    _invocation_count += 1
    invocation = _invocation_count
    evicted = _evict_tex_page_cache() if cold else 0
    with tempfile.TemporaryDirectory(prefix=f"latexy-bench-{case}-") as directory:
        work = Path(directory)
        (work / "resume.tex").write_text(source, encoding="utf-8")
        before = _read_cpu_stat()
        started = time.perf_counter()
        pass_seconds: list[float] = []
        pass_returncodes: list[int] = []
        page_count = None
        rerun = False
        for pass_number in (1, 2, 3):
            if pass_number > 1 and not rerun:
                break
            pass_started = time.perf_counter()
            completed = subprocess.run(
                [
                    "pdflatex",
                    "-interaction=nonstopmode",
                    "-halt-on-error",
                    "-synctex=1",
                    "-jobname",
                    "resume",
                    "resume.tex",
                ],
                cwd=work,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=180,
                check=False,
            )
            pass_seconds.append(round(time.perf_counter() - pass_started, 6))
            pass_returncodes.append(int(completed.returncode))
            log_file = work / "resume.log"
            log = log_file.read_text(encoding="utf-8", errors="replace") if log_file.is_file() else ""
            match = _PAGES.search(log)
            if match:
                page_count = int(match.group(1))
            rerun = bool(_RERUN.search(log))
            if completed.returncode != 0:
                break
        wall_seconds = round(time.perf_counter() - started, 6)
        after = _read_cpu_stat()
        pdf = work / "resume.pdf"
        return {
            "case": case,
            "run": run_number,
            "container_invocation": invocation,
            "process_age_seconds": round(time.time() - _process_started_at, 3),
            "cold_requested": cold,
            "cold_cache_evicted_files": evicted,
            "wall_seconds": wall_seconds,
            "pass_count": len(pass_seconds),
            "pass_seconds": pass_seconds,
            "pass_returncodes": pass_returncodes,
            "page_count": page_count,
            "pdf_bytes": pdf.stat().st_size if pdf.is_file() else None,
            "cpu_stat_available": bool(before and after),
            "cpu_stat_before": before,
            "cpu_stat_after": after,
            "cpu_stat_delta": _delta(before, after),
        }


def _bench(case: str, runs: int, *, cold: bool = False) -> dict[str, Any]:
    if case not in _CASES:
        raise ValueError("unknown benchmark case")
    runs = max(1, min(int(runs), 20))
    samples = [_compile_once(case, number + 1, cold=cold and number == 0) for number in range(runs)]
    return {
        "app": APP_NAME,
        "case": case,
        "runs": runs,
        "cold": cold,
        "pid": os.getpid(),
        "process_age_seconds": round(time.time() - _process_started_at, 3),
        "samples": samples,
    }


@app.function(image=_image, timeout=900, scaledown_window=300)
def bench_default(case: str = "resume", runs: int = 3, cold: bool = False) -> dict[str, Any]:
    """Modal default resource request (no explicit cpu/memory)."""
    return _bench(case, runs, cold=cold)


@app.function(
    image=_image,
    timeout=900,
    scaledown_window=300,
    cpu=1.0,
    memory=2048,
)
def bench_explicit(case: str = "resume", runs: int = 3, cold: bool = False) -> dict[str, Any]:
    """Explicit 1.0 CPU / 2048 MiB request."""
    return _bench(case, runs, cold=cold)


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * percentile
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def _summarize(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for result in results:
        samples = result["samples"]
        walls = [sample["wall_seconds"] for sample in samples]
        throttled = [sample["cpu_stat_delta"].get("nr_throttled", 0) for sample in samples]
        throttled_usec = [sample["cpu_stat_delta"].get("throttled_usec", 0) for sample in samples]
        usage = [sample["cpu_stat_delta"].get("usage_usec", 0) for sample in samples]
        cpu_available = sum(1 for sample in samples if sample.get("cpu_stat_available"))
        rows.append(
            {
                "config": result.get("config", "unknown"),
                "case": result["case"],
                "n": len(samples),
                "wall_p50": _percentile(walls, 0.50),
                "wall_p95": _percentile(walls, 0.95),
                "pass_counts": sorted({sample["pass_count"] for sample in samples}),
                "pages": sorted({sample["page_count"] for sample in samples if sample["page_count"]}),
                "cpu_stat_samples": cpu_available,
                "nr_throttled_sum": sum(throttled) if cpu_available else None,
                "throttled_usec_sum": sum(throttled_usec) if cpu_available else None,
                "usage_usec_p50": _percentile([float(value) for value in usage], 0.50) if cpu_available else None,
                "cold_first_wall": walls[0] if walls else None,
                "cold_cache_evicted_files": samples[0].get("cold_cache_evicted_files", 0),
            }
        )
    return rows


def _run_local_benchmark(case: str, runs: int, label: str) -> dict[str, Any]:
    result = _bench(case, runs)
    result["config"] = label
    return result


def local_benchmark(cases: str = "resume,ten_page", runs: int = 6) -> list[dict[str, Any]]:
    """Run the same workload in this process for environments without Modal."""
    results = []
    for case in [item.strip() for item in cases.split(",") if item.strip() in _CASES]:
        result = _run_local_benchmark(case, runs, "local-process")
        results.append(result)
    return results


@app.local_entrypoint()
def benchmark(cases: str = "resume,ten_page", runs: int = 6, cold_runs: int = 1) -> None:
    """Run the deployed benchmark functions and print p50/p95 with sample sizes."""
    selected = [case.strip() for case in cases.split(",") if case.strip() in _CASES]
    if not selected:
        raise ValueError("No valid benchmark cases selected")
    results: list[dict[str, Any]] = []
    for case in selected:
        for label, function in (
            ("default", bench_default),
            ("cpu=1.0,mem=2048", bench_explicit),
        ):
            # A cold-cache call evicts TeX/font pages and reports that sample
            # separately. The "warm" call follows in the same container.
            cold = function.remote(case=case, runs=max(1, cold_runs), cold=True)
            cold["config"] = f"{label} (evicted-cache invocation)"
            results.append(cold)
            warm = function.remote(case=case, runs=max(1, runs), cold=False)
            warm["config"] = f"{label} (warm)"
            results.append(warm)

    print(json.dumps(results, indent=2))
    print("\n| config | case | n | wall p50 (s) | wall p95 (s) | passes | pages | cpu.stat n | nr_throttled | throttled_usec |")
    print("|---|---|---:|---:|---:|---|---:|---:|---:|---:|")
    for row in _summarize(results):
        p50 = f"{row['wall_p50']:.3f}" if row["wall_p50"] is not None else "-"
        p95 = f"{row['wall_p95']:.3f}" if row["wall_p95"] is not None else "-"
        if row["cpu_stat_samples"]:
            throttled = str(row["nr_throttled_sum"])
            throttled_usec = str(row["throttled_usec_sum"])
        else:
            throttled = throttled_usec = "n/a"
        print(
            f"| {row['config']} | {row['case']} | {row['n']} | {p50} | {p95} | "
            f"{row['pass_counts']} | {row['pages']} | {row['cpu_stat_samples']} | "
            f"{throttled} | {throttled_usec} |"
        )
    print(
        "\nSample-size note: p95 with n<20 is a nearest-order statistic, not a "
        "high-confidence tail estimate. Evicted-cache rows drop clean TeX/font "
        "pages with POSIX_FADV_DONTNEED and are reported separately from warm rows."
    )
