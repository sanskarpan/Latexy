"""Bounded per-compile stage spans for latency diagnosis (#2337).

The production compile path spans an API process, a Modal/Celery worker, an
object store and a database.  This module keeps one low-overhead collector per
compile invocation and emits a single structured ``compile_job_spans`` log line
at the terminal boundary (success or failure).

Privacy contract:
* Only fixed attribute keys and bounded scalars are accepted.  Free-form text
  that could contain resume content, PII, tokens or a presigned URL is dropped.
* A span never carries document source, user identifiers or object keys.
* The collector is thread-local; parallel finalization work binds the same
  collector explicitly with :func:`with_active`.

The collector is deliberately independent of OpenTelemetry so it works even
when tracing is disabled in a Modal container.
"""
from __future__ import annotations

import contextvars
import logging
import math
import re
import threading
import time
from typing import Any, Callable, Optional

# Fixed, allowlisted span names.  Keeping this closed prevents accidental
# high-cardinality or per-user span labels in metrics/logs.
SPAN_NAMES = frozenset({
    "worker_claim", "worker_start", "queue_wait", "validation", "source_prepare_stage",
    "cache_lookup", "cache_coalesce_wait", "pdflatex_pass", "bibtex_pass",
    "pdftotext", "geometry", "r2_put", "r2_head", "artifact_download",
    "finalize_db_connect", "finalize_query", "finalize_authority_lock_wait",
    "finalize_advisory_lock_wait", "finalize_manifest_commit",
    "finalize_durable_commit", "finalize_storage_failure",
    "finalization_total", "terminal_pdf_url", "terminal_publish",
})
# Existing callers already record these phases directly; avoid double-counting
# the Prometheus histogram when the same observation is collected here.
_METRIC_EXCLUDED = frozenset({"queue_wait"})

_SAFE_ATTRIBUTE_KEY = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_SAFE_ATTRIBUTE_TEXT = re.compile(r"^[A-Za-z0-9_.:-]{0,64}$")
_FORBIDDEN_ATTRIBUTE_PARTS = (
    "user", "email", "token", "secret", "password", "url", "source", "prompt",
    "device", "resume", "credential", "authorization",
)
_MAX_ATTRIBUTES = 8
_MAX_SPANS = 64
_MAX_STRING = 64

_state: contextvars.ContextVar[Optional["CompileSpanCollector"]] = contextvars.ContextVar(
    "latexy_compile_span_collector", default=None
)
# Threads spawned by ThreadPoolExecutor do not inherit contextvars.  A plain
# thread-local fallback is bound by ``with_active`` for those workers.
_thread_state = threading.local()


def _clean_attributes(attributes: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, value in list(attributes.items())[:_MAX_ATTRIBUTES]:
        if not isinstance(key, str) or not _SAFE_ATTRIBUTE_KEY.fullmatch(key):
            continue
        if any(part in key for part in _FORBIDDEN_ATTRIBUTE_PARTS):
            continue
        if isinstance(value, bool):
            clean[key] = value
        elif isinstance(value, int) and not isinstance(value, bool):
            clean[key] = value
        elif isinstance(value, float):
            if math.isfinite(value):
                clean[key] = round(value, 3)
        elif isinstance(value, str):
            if len(value) <= _MAX_STRING and _SAFE_ATTRIBUTE_TEXT.fullmatch(value):
                clean[key] = value
    return clean


class _Span:
    """One stage measurement.  Safe to finish more than once."""

    __slots__ = ("_collector", "name", "_attributes", "_started", "_finished", "_outcome")

    def __init__(self, collector: "CompileSpanCollector", name: str, attributes: dict[str, Any]):
        self._collector = collector
        self.name = name
        self._attributes = _clean_attributes(attributes)
        self._started = time.perf_counter()
        self._finished = False
        self._outcome = "success"

    def __enter__(self) -> "_Span":
        self._started = time.perf_counter()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None:
            cancelled = (
                isinstance(exc, (KeyboardInterrupt, SystemExit))
                or type(exc).__name__ == "CancelledError"
            )
            self._outcome = "cancelled" if cancelled else "error"
            self._attributes.setdefault("error", type(exc).__name__[:64])
        self.finish(self._outcome)
        return False

    def set(self, key: str, value: Any) -> None:
        clean = _clean_attributes({key: value})
        self._attributes.update(clean)

    def finish(self, outcome: str = "success") -> None:
        if self._finished:
            return
        self._finished = True
        if outcome in {"success", "error", "cancelled"}:
            self._outcome = outcome
        self._collector._append(self.name, time.perf_counter() - self._started, self._outcome, self._attributes)


class _NoopSpan:
    __slots__ = ()

    def __enter__(self) -> "_NoopSpan":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def set(self, key: str, value: Any) -> None:
        return None

    def finish(self, outcome: str = "success") -> None:
        return None


_NOOP_SPAN = _NoopSpan()


class CompileSpanCollector:
    """Thread-safe, bounded span buffer for one compile invocation."""

    def __init__(self, *, max_spans: int = _MAX_SPANS):
        self._spans: list[dict[str, Any]] = []
        self._context: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._max_spans = max(1, int(max_spans))
        self.outcome: Optional[str] = None

    def bind(self) -> "CompileSpanCollector":
        _state.set(self)
        _thread_state.collector = self
        return self

    def unbind(self) -> None:
        _state.set(None)
        if getattr(_thread_state, "collector", None) is self:
            _thread_state.collector = None

    def span(self, name: str, **attributes: Any) -> _Span:
        if name not in SPAN_NAMES:
            return _NOOP_SPAN  # type: ignore[return-value]
        return _Span(self, name, attributes)

    def start(self, name: str, **attributes: Any) -> _Span:
        """Start a span that will be finished explicitly or by a caller's finally."""
        return self.span(name, **attributes)

    def _append(self, name: str, seconds: float, outcome: str, attributes: dict[str, Any]) -> None:
        if not math.isfinite(seconds) or seconds < 0:
            seconds = 0.0
        with self._lock:
            if len(self._spans) >= self._max_spans:
                return
            self._spans.append({
                "name": name,
                "duration_ms": round(seconds * 1000, 3),
                "outcome": outcome if outcome in {"success", "error", "cancelled"} else "error",
                **attributes,
            })
        # Feed the existing bounded Prometheus phase metric for names that are
        # already part of the closed phase vocabulary.  Never add a dynamic
        # label from document/user data.
        try:
            from .engine_observability import PHASES, record_phase

            if name in PHASES and name not in _METRIC_EXCLUDED:
                record_phase(name, seconds, outcome)
        except Exception:
            pass

    def set_context(self, key: str, value: Any) -> None:
        clean = _clean_attributes({key: value})
        if not clean:
            return
        with self._lock:
            self._context.update(clean)

    def bump(self, key: str, delta: int = 1) -> None:
        if not isinstance(delta, int) or isinstance(delta, bool) or delta < 0:
            return
        with self._lock:
            self._context[key] = int(self._context.get(key, 0)) + delta

    def set_outcome(self, outcome: str) -> None:
        if outcome in {"success", "error", "cancelled", "cache_hit"} or outcome:
            self.outcome = str(outcome)[:64]

    def snapshot(self) -> tuple[list[dict[str, Any]], dict[str, Any], int]:
        with self._lock:
            return list(self._spans), dict(self._context), len(self._spans)

    def emit(self, logger: logging.Logger, job_id: str, *, outcome: str, **extra: Any) -> None:
        spans, context, span_count = self.snapshot()
        payload: dict[str, Any] = {
            "job_id": job_id,
            "outcome": outcome or self.outcome or "unknown",
            "span_count": span_count,
            "spans": spans,
        }
        payload.update(context)
        payload.update(_clean_attributes(extra))
        logger.info("compile_job_spans", extra=payload)

    def __enter__(self) -> "CompileSpanCollector":
        return self.bind()

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.unbind()
        return False


def current_collector() -> Optional[CompileSpanCollector]:
    collector = _state.get()
    if collector is not None:
        return collector
    return getattr(_thread_state, "collector", None)


def bind(collector: CompileSpanCollector) -> None:
    collector.bind()


def unbind() -> None:
    collector = current_collector()
    if collector is not None:
        collector.unbind()
    else:
        _state.set(None)
        _thread_state.collector = None


def span(name: str, **attributes: Any) -> Any:
    """Return a real span when a collector is active, otherwise a no-op span."""
    collector = current_collector()
    if collector is None or name not in SPAN_NAMES:
        return _NOOP_SPAN
    return collector.span(name, **attributes)


def start(name: str, **attributes: Any) -> Any:
    return span(name, **attributes)


def record(name: str, seconds: float, **attributes: Any) -> None:
    collector = current_collector()
    if collector is None or name not in SPAN_NAMES:
        return
    attributes.setdefault("outcome", "success")
    outcome = str(attributes.pop("outcome"))
    collector._append(name, seconds, outcome, _clean_attributes(attributes))


def set_context(key: str, value: Any) -> None:
    collector = current_collector()
    if collector is not None:
        collector.set_context(key, value)


def bump(key: str, delta: int = 1) -> None:
    collector = current_collector()
    if collector is not None:
        collector.bump(key, delta)


def terminal_metrics() -> dict[str, Any]:
    """Return the bounded stage summary attached to a terminal event.

    Only fixed span names and their aggregated milliseconds cross the event
    boundary.  Span attributes are deliberately omitted: they can contain
    object kinds and sizes but never document or user data, and the terminal
    event does not need either.
    """
    collector = current_collector()
    if collector is None:
        return {}
    spans, context, span_count = collector.snapshot()
    if not spans:
        return {}
    totals: dict[str, float] = {}
    for item in spans:
        name = item.get("name")
        duration = item.get("duration_ms")
        if not isinstance(name, str) or not isinstance(duration, (int, float)):
            continue
        totals[name] = round(float(totals.get(name, 0.0)) + float(duration), 3)
    metrics: dict[str, Any] = {
        "stage_timings": dict(sorted(totals.items())),
        "stage_span_count": span_count,
    }
    passes = context.get("pdflatex_passes")
    if isinstance(passes, int) and not isinstance(passes, bool) and passes >= 1:
        metrics["pdflatex_passes"] = passes
    return metrics


def with_active(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Bind the submitting thread's collector inside a worker thread.

    ThreadPoolExecutor does not copy contextvars, so callers must capture the
    wrapper *before* submitting the job.  When no collector is active the
    original callable is returned unchanged.
    """
    collector = current_collector()
    if collector is None:
        return fn

    def _bound(*args: Any, **kwargs: Any) -> Any:
        previous = getattr(_thread_state, "collector", None)
        _thread_state.collector = collector
        try:
            return fn(*args, **kwargs)
        finally:
            _thread_state.collector = previous

    return _bound
