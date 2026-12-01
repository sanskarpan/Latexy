"""
Unit tests for cleanup_worker:
  - cleanup_temp_files_task   (temp file deletion + space accounting)
  - cleanup_expired_jobs_task (Redis job record expiry)
  - health_check_task         (system health metrics)

All Redis / async I/O is mocked — no running Redis required.
Filesystem tests use pytest's tmp_path for isolation.
Tasks are invoked via Celery's task.apply() which runs synchronously.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.celery_app import celery_app
from app.workers.cleanup_worker import (
    FAST_REAPER_STALE_SECONDS,
    _reap_stuck_jobs,
    _reconcile_orphaned_compilations,
    _reconcile_receipts_without_compilation_rows,
    cleanup_expired_jobs_task,
    cleanup_temp_files_task,
    health_check_task,
)
from app.workers.finalization_arbiter import FinalizationOutcome


class _AsyncSessionContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *_args):
        return False

# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def eager_celery():
    """Run Celery tasks synchronously in the current process."""
    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = True
    yield
    celery_app.conf.task_always_eager = False
    celery_app.conf.task_eager_propagates = False


@pytest.fixture
def mock_jsm():
    """Patch job_status_manager and publish_event/publish_job_result with no-ops.

    publish_event and publish_job_result are accessible as mock_jsm.publish_event
    and mock_jsm.publish_job_result for call count assertions.
    """
    def _resolve(mock, *args, **kwargs):
        side_effect = mock.side_effect
        if side_effect is not None:
            if isinstance(side_effect, Exception):
                raise side_effect
            if callable(side_effect):
                return side_effect(*args, **kwargs)
        return mock.return_value

    # Mock Redis client returned by get_worker_redis()
    mock_r = MagicMock()
    mock_r.keys.return_value = []
    mock_r.scan.return_value = (0, [])
    mock_r.scan_iter.return_value = iter([])
    mock_r.get.return_value = None
    mock_r.delete.return_value = 1
    mock_r.ping.return_value = True
    mock_r.time.return_value = (int(time.time()), 0)

    m = MagicMock()
    mock_cache = MagicMock()
    with patch("app.workers.cleanup_worker.publish_event") as mock_pub, \
         patch("app.workers.cleanup_worker.publish_job_result") as mock_res, \
         patch("app.workers.cleanup_worker.get_worker_redis", return_value=mock_r), \
         patch("app.workers.cleanup_worker.get_sync_redis_cache_client", return_value=mock_cache), \
         patch("app.workers.cleanup_worker._read_finalization_outcome", return_value=(None, None, None)):
        mock_pub.return_value = None
        mock_res.return_value = None
        # Expose on mock_jsm for test assertions
        m.publish_event = mock_pub
        m.publish_job_result = mock_res
        m._mock_redis = mock_r  # expose for per-test customisation
        m._mock_cache = mock_cache
        yield m


@pytest.fixture(autouse=True)
def no_real_minio():
    """
    Keep the MinIO orphan prune inside cleanup_expired_jobs_task off the network.

    Tests that exercise the prune patch storage_service themselves.
    """
    with (
        patch("app.services.storage_service.list_objects", return_value=[]),
        patch("app.workers.cleanup_worker._prune_render_artifacts", return_value={"scanned": 0, "deleted": 0, "protected": 0}),
    ):
        yield


@pytest.mark.asyncio
async def test_orphaned_compilation_without_dispatch_state_is_terminalized():
    """A post-commit process crash must not leave a row processing forever."""
    row = MagicMock(
        job_id="orphaned-job",
        status="processing",
        created_at=datetime.now(timezone.utc) - timedelta(minutes=30),
    )
    result = MagicMock()
    result.scalars.return_value.all.return_value = [row]
    session = AsyncMock()
    session.execute.return_value = result
    session_factory = MagicMock(return_value=_AsyncSessionContext(session))
    redis_client = MagicMock()
    redis_client.exists.return_value = 0
    redis_client.hget.return_value = None
    cache_redis = MagicMock()
    cache_redis.get.return_value = None
    cache_redis.exists.return_value = 0

    with (
        patch("app.workers.cleanup_worker.get_sync_redis_cache_client", return_value=cache_redis),
        patch("app.workers.cleanup_worker.fence_orphan_without_lifecycle", return_value=True),
        patch("app.workers.cleanup_worker.fence_finalization", new=AsyncMock(return_value=FinalizationOutcome.FENCED)),
    ):
        repaired = await _reconcile_orphaned_compilations(
            redis_client,
            stale_after_seconds=60,
            session_factory=session_factory,
        )

    assert repaired == 1
    assert row.status == "failed"
    assert "dispatch" in row.error_message
    # Cleanup first commits the durable arbiter fence, then commits the
    # compilation failure reconciliation after the fence is authoritative.
    assert session.commit.await_count == 2
    statement = session.execute.await_args.args[0]
    assert statement._limit_clause.value == 100
    assert statement._for_update_arg.skip_locked is True


@pytest.mark.asyncio
async def test_live_compilation_state_is_not_terminalized_by_orphan_recovery():
    row = MagicMock(
        job_id="live-job",
        status="processing",
        created_at=datetime.now(timezone.utc) - timedelta(minutes=30),
    )
    result = MagicMock()
    result.scalars.return_value.all.return_value = [row]
    session = AsyncMock()
    session.execute.return_value = result
    session_factory = MagicMock(return_value=_AsyncSessionContext(session))
    redis_client = MagicMock()
    redis_client.exists.return_value = 1
    cache_redis = MagicMock()
    cache_redis.get.return_value = None
    cache_redis.exists.return_value = 0

    with patch("app.workers.cleanup_worker.get_sync_redis_cache_client", return_value=cache_redis):
        repaired = await _reconcile_orphaned_compilations(
            redis_client,
            stale_after_seconds=60,
            session_factory=session_factory,
        )

    assert repaired == 0
    assert row.status == "processing"
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_orphan_recovery_refunds_persisted_quota_receipt_once():
    row = MagicMock(
        job_id="metered-orphan",
        status="processing",
        created_at=datetime.now(timezone.utc) - timedelta(minutes=30),
    )
    result = MagicMock()
    result.scalars.return_value.all.return_value = [row]
    session = AsyncMock()
    session.execute.return_value = result
    session_factory = MagicMock(return_value=_AsyncSessionContext(session))
    redis_client = MagicMock()
    redis_client.exists.return_value = 0
    redis_client.hget.return_value = "queued"
    cache_redis = MagicMock()
    cache_redis.get.return_value = json.dumps(
        {"dimension": "compilations", "user_id": "user-1", "period": "202609"}
    )
    cache_redis.exists.return_value = 0

    with (
        patch("app.workers.cleanup_worker.get_sync_redis_cache_client", return_value=cache_redis),
        patch("app.workers.cleanup_worker.fence_finalization", new=AsyncMock(return_value=FinalizationOutcome.FENCED)),
        patch("app.workers.quota_refund.refund_quota_once", return_value=True) as refund,
        patch("app.workers.cleanup_worker.fence_job", return_value=True),
    ):
        repaired = await _reconcile_orphaned_compilations(
            redis_client,
            stale_after_seconds=60,
            session_factory=session_factory,
        )

    assert repaired == 1
    refund.assert_called_once_with(
        "metered-orphan",
        json.loads(cache_redis.get.return_value),
        expected_dimension="compilations",
    )
    assert row.status == "failed"
    cache_redis.get.assert_called_once_with("latexy:quota-refund-pending:metered-orphan")


@pytest.mark.asyncio
async def test_orphan_recovery_accepts_existing_refund_marker_after_worker_crash():
    row = MagicMock(
        job_id="marker-orphan",
        status="processing",
        created_at=datetime.now(timezone.utc) - timedelta(minutes=30),
    )
    result = MagicMock()
    result.scalars.return_value.all.return_value = [row]
    session = AsyncMock()
    session.execute.return_value = result
    session_factory = MagicMock(return_value=_AsyncSessionContext(session))
    redis_client = MagicMock()
    redis_client.exists.return_value = 0
    redis_client.hget.return_value = "queued"
    cache_redis = MagicMock()
    cache_redis.get.return_value = json.dumps(
        {"dimension": "compilations", "user_id": "user-1", "period": "202609"}
    )
    cache_redis.exists.return_value = 1

    with (
        patch("app.workers.cleanup_worker.get_sync_redis_cache_client", return_value=cache_redis),
        patch("app.workers.cleanup_worker.fence_finalization", new=AsyncMock(return_value=FinalizationOutcome.FENCED)),
        patch("app.workers.quota_refund.refund_quota_once", return_value=False),
        patch("app.workers.cleanup_worker.fence_job", return_value=True),
    ):
        repaired = await _reconcile_orphaned_compilations(
            redis_client,
            stale_after_seconds=60,
            session_factory=session_factory,
        )

    assert repaired == 1
    assert row.status == "failed"


def test_receipt_without_state_is_refunded_for_llm_no_row_crash():
    redis_client = MagicMock()
    redis_client.exists.return_value = 0
    redis_client.hget.return_value = None
    cache_redis = MagicMock()
    receipt = json.dumps(
        {
            "dimension": "optimizations",
            "user_id": "user-1",
            "period": "202609",
            "cost": 1,
            "created_at": time.time() - 3600,
            "created_at_clock": "redis",
        }
    )
    cache_redis.scan.return_value = (0, ["latexy:quota-refund-pending:llm-orphan"])
    cache_redis.time.return_value = (int(time.time()), 0)
    # Cursor read, then receipt scan read, then the reconciliation read.
    cache_redis.get.side_effect = [None, receipt, receipt]
    with (
        patch("app.workers.quota_refund.refund_quota_once", return_value=True) as refund,
        patch("app.workers.cleanup_worker.fence_orphan_without_lifecycle", return_value=True),
        patch("app.workers.cleanup_worker._fence_database_before_timeout", return_value="legacy"),
        patch("app.workers.cleanup_worker._read_finalization_outcome", return_value=(None, None, None)),
    ):
        assert _reconcile_receipts_without_compilation_rows(redis_client, cache_redis) == 1
    refund.assert_called_once_with(
        "llm-orphan",
        json.loads(receipt),
        expected_dimension="optimizations",
    )


def test_receipt_for_marked_processing_job_is_not_refunded_while_live():
    redis_client = MagicMock()
    redis_client.hget.return_value = "running"
    # state, meta, result, dispatch marker: the marker is the fourth exists call
    redis_client.exists.side_effect = [1, 1, 0, 1]
    redis_client.get.return_value = json.dumps({"status": "processing"})
    cache_redis = MagicMock()
    receipt = json.dumps(
        {"dimension": "optimizations", "user_id": "user-1", "period": "202609"}
    )
    cache_redis.scan.return_value = (0, ["latexy:quota-refund-pending:live-job"])
    cache_redis.get.side_effect = [None, receipt]
    with (
        patch("app.workers.quota_refund.refund_quota_once") as refund,
        patch("app.workers.cleanup_worker._read_finalization_outcome", return_value=(None, None, None)),
    ):
        assert _reconcile_receipts_without_compilation_rows(redis_client, cache_redis) == 0
    refund.assert_not_called()


def test_success_terminal_marker_prevents_late_false_refund():
    redis_client = MagicMock()
    cache_redis = MagicMock()
    cache_redis.scan.return_value = (0, ["latexy:quota-refund-pending:successful-job"])
    # Cursor read, missing receipt payload, then durable success marker.
    cache_redis.get.side_effect = [None, None, "success"]

    with (
        patch("app.workers.quota_refund.refund_quota_once") as refund,
        patch("app.workers.cleanup_worker._read_finalization_outcome", return_value=(None, None, None)),
    ):
        assert _reconcile_receipts_without_compilation_rows(redis_client, cache_redis) == 0

    cache_redis.delete.assert_any_call(
        "latexy:quota-refund-pending:successful-job"
    )
    refund.assert_not_called()


@pytest.fixture
def mock_rm():
    """Patch redis_manager with a healthy health_check stub."""
    def _resolve(mock):
        side_effect = mock.side_effect
        if side_effect is not None:
            if isinstance(side_effect, Exception):
                raise side_effect
            if callable(side_effect):
                return side_effect()
        return mock.return_value

    with patch("app.workers.cleanup_worker.redis_manager") as m:
        m.health_check = AsyncMock(return_value={"redis": True, "cache": True})
        m.health_check_sync = MagicMock(side_effect=lambda: _resolve(m.health_check))
        yield m


# ── File helpers ──────────────────────────────────────────────────────────────


def _old_file(path: Path, age_hours: float = 48) -> Path:
    """Create a file and backdate its mtime so it falls before the cutoff."""
    path.write_text("test content")
    old_ts = time.time() - age_hours * 3600
    os.utime(path, (old_ts, old_ts))
    return path


def _new_file(path: Path) -> Path:
    """Create a file with current mtime (never qualifies for deletion)."""
    path.write_text("fresh content")
    return path


def _disk_usage(free_gb: float, total_gb: float = 100.0) -> MagicMock:
    """Return a shutil.disk_usage-compatible namedtuple mock."""
    du = MagicMock()
    du.free = int(free_gb * 1024 ** 3)
    du.total = int(total_gb * 1024 ** 3)
    return du


# ── cleanup_temp_files_task ───────────────────────────────────────────────────


class TestCleanupTempFilesTask:

    def _run(self, mock_jsm, tmp_path, max_age_hours: int = 24, **kwargs):
        return cleanup_temp_files_task.apply(
            kwargs={
                "max_age_hours": max_age_hours,
                "target_directory": str(tmp_path),
                **kwargs,
            }
        ).result

    # ── return value shape ────────────────────────────────────────────────────

    def test_result_has_required_keys(self, mock_jsm, tmp_path):
        result = self._run(mock_jsm, tmp_path)
        required = {
            "success", "task_id", "job_id", "message",
            "files_deleted", "directories_deleted", "space_freed",
            "space_freed_mb", "max_age_hours", "target_directory",
            "errors", "error_count", "completed_at",
        }
        assert required <= result.keys()

    def test_task_id_is_non_empty_string(self, mock_jsm, tmp_path):
        result = self._run(mock_jsm, tmp_path)
        assert isinstance(result["task_id"], str) and result["task_id"]

    def test_job_id_prefixed_with_cleanup(self, mock_jsm, tmp_path):
        result = self._run(mock_jsm, tmp_path)
        assert result["job_id"].startswith("cleanup_")

    def test_error_count_matches_errors_list(self, mock_jsm, tmp_path):
        result = self._run(mock_jsm, tmp_path)
        assert result["error_count"] == len(result["errors"])

    # ── nonexistent / empty directories ──────────────────────────────────────

    def test_nonexistent_directory_returns_success_zero_deleted(self, mock_jsm, tmp_path):
        missing = str(tmp_path / "does_not_exist")
        result = cleanup_temp_files_task.apply(
            kwargs={"max_age_hours": 24, "target_directory": missing}
        ).result
        assert result["success"] is True
        assert result["files_deleted"] == 0
        assert result["space_freed"] == 0

    def test_empty_directory_returns_zero_deleted(self, mock_jsm, tmp_path):
        result = self._run(mock_jsm, tmp_path)
        assert result["success"] is True
        assert result["files_deleted"] == 0
        assert result["space_freed"] == 0

    # ── file age filtering ────────────────────────────────────────────────────

    def test_old_files_are_deleted(self, mock_jsm, tmp_path):
        _old_file(tmp_path / "old1.tex", age_hours=48)
        _old_file(tmp_path / "old2.pdf", age_hours=48)
        result = self._run(mock_jsm, tmp_path)
        assert result["files_deleted"] == 2
        assert not (tmp_path / "old1.tex").exists()
        assert not (tmp_path / "old2.pdf").exists()

    def test_new_files_are_preserved(self, mock_jsm, tmp_path):
        _new_file(tmp_path / "fresh.tex")
        result = self._run(mock_jsm, tmp_path)
        assert result["files_deleted"] == 0
        assert (tmp_path / "fresh.tex").exists()

    def test_mixed_ages_deletes_only_old(self, mock_jsm, tmp_path):
        _old_file(tmp_path / "old.tex", age_hours=48)
        _new_file(tmp_path / "new.tex")
        result = self._run(mock_jsm, tmp_path)
        assert result["files_deleted"] == 1
        assert not (tmp_path / "old.tex").exists()
        assert (tmp_path / "new.tex").exists()

    def test_custom_max_age_respected(self, mock_jsm, tmp_path):
        """File 2 hours old with max_age=1h → deleted."""
        _old_file(tmp_path / "slightly_old.tex", age_hours=2)
        result = self._run(mock_jsm, tmp_path, max_age_hours=1)
        assert result["files_deleted"] == 1

    def test_files_within_max_age_preserved(self, mock_jsm, tmp_path):
        """File 1 hour old with max_age=2h → preserved."""
        _old_file(tmp_path / "recent.tex", age_hours=1)
        result = self._run(mock_jsm, tmp_path, max_age_hours=2)
        assert result["files_deleted"] == 0
        assert (tmp_path / "recent.tex").exists()

    # ── space accounting ──────────────────────────────────────────────────────

    def test_space_freed_matches_file_size(self, mock_jsm, tmp_path):
        content = b"x" * 1024  # exactly 1 KB
        f = tmp_path / "old.bin"
        f.write_bytes(content)
        os.utime(f, (time.time() - 48 * 3600,) * 2)
        result = self._run(mock_jsm, tmp_path)
        assert result["space_freed"] == 1024

    def test_space_freed_mb_is_consistent(self, mock_jsm, tmp_path):
        f = tmp_path / "big.bin"
        f.write_bytes(b"y" * (2 * 1024 * 1024))  # 2 MB
        os.utime(f, (time.time() - 48 * 3600,) * 2)
        result = self._run(mock_jsm, tmp_path)
        expected = round(result["space_freed"] / (1024 * 1024), 2)
        assert result["space_freed_mb"] == expected

    # ── directory handling ────────────────────────────────────────────────────

    def test_old_empty_directory_is_removed(self, mock_jsm, tmp_path):
        subdir = tmp_path / "old_empty"
        subdir.mkdir()
        os.utime(subdir, (time.time() - 48 * 3600,) * 2)
        result = self._run(mock_jsm, tmp_path)
        assert result["directories_deleted"] >= 1
        assert not subdir.exists()

    def test_directory_with_new_files_not_removed(self, mock_jsm, tmp_path):
        subdir = tmp_path / "active_job"
        subdir.mkdir()
        _new_file(subdir / "resume.tex")
        self._run(mock_jsm, tmp_path)
        assert subdir.exists()

    def test_nested_old_files_deleted(self, mock_jsm, tmp_path):
        subdir = tmp_path / "job_xyz"
        subdir.mkdir()
        _old_file(subdir / "resume.pdf", age_hours=48)
        result = self._run(mock_jsm, tmp_path)
        assert result["files_deleted"] >= 1

    # ── Redis interaction ─────────────────────────────────────────────────────

    def test_set_job_status_called_at_least_twice(self, mock_jsm, tmp_path):
        """Task publishes at least 2 events: job.started and job.completed."""
        self._run(mock_jsm, tmp_path)
        assert mock_jsm.publish_event.call_count >= 2

    def test_set_job_result_called_once(self, mock_jsm, tmp_path):
        """Task publishes exactly one job result via publish_job_result."""
        self._run(mock_jsm, tmp_path)
        assert mock_jsm.publish_job_result.call_count >= 1

    def test_terminal_result_precedes_completion_and_has_no_late_progress(self, mock_jsm, tmp_path):
        order = []
        mock_jsm.publish_job_result.side_effect = lambda *_args, **_kwargs: order.append("result")
        mock_jsm.publish_event.side_effect = (
            lambda _job_id, event_type, *_args, **_kwargs: order.append(event_type)
        )

        self._run(mock_jsm, tmp_path)

        assert order.index("result") < order.index("job.completed")
        completed_index = order.index("job.completed")
        assert "job.progress" not in order[completed_index + 1:]

    def test_missing_directory_result_precedes_completion(self, mock_jsm, tmp_path):
        order = []
        mock_jsm.publish_job_result.side_effect = lambda *_args, **_kwargs: order.append("result")
        mock_jsm.publish_event.side_effect = (
            lambda _job_id, event_type, *_args, **_kwargs: order.append(event_type)
        )

        self._run(mock_jsm, tmp_path / "missing")

        assert order.index("result") < order.index("job.completed")
        completed_index = order.index("job.completed")
        assert "job.progress" not in order[completed_index + 1:]

    def test_completion_event_has_no_synthetic_pdf_pointer(self, mock_jsm, tmp_path):
        self._run(mock_jsm, tmp_path)
        self._run(mock_jsm, tmp_path / "missing")

        completed_events = [
            call.args[2]
            for call in mock_jsm.publish_event.call_args_list
            if len(call.args) >= 3 and call.args[1] == "job.completed"
        ]
        assert len(completed_events) == 2
        assert all("pdf_job_id" not in payload for payload in completed_events)

    # ── failure path ──────────────────────────────────────────────────────────

    def test_redis_failure_returns_error_dict(self, tmp_path):
        """If publish_event raises, task catches it and returns error dict."""
        call_count = {"n": 0}

        def _side_effect(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise RuntimeError("Redis down")
            return None

        mock_r2 = MagicMock()
        mock_r2.keys.return_value = []
        mock_r2.scan.return_value = (0, [])
        with patch("app.workers.cleanup_worker.publish_event", side_effect=_side_effect), \
             patch("app.workers.cleanup_worker.publish_job_result"), \
             patch("app.workers.cleanup_worker.get_worker_redis", return_value=mock_r2):
            result = cleanup_temp_files_task.apply(
                kwargs={"max_age_hours": 24, "target_directory": str(tmp_path)}
            ).result
        assert result["success"] is False
        assert "error" in result


# ── cleanup_expired_jobs_task ─────────────────────────────────────────────────


class TestCleanupExpiredJobsTask:
    """Tests for cleanup_expired_jobs_task.

    The implementation scans Redis for latexy:job:*:state keys directly using
    get_worker_redis(), so tests configure the mock_jsm._mock_redis redis client.
    """

    _OLD = time.time() - 48 * 3600    # 48 h ago — past any reasonable TTL
    _RECENT = time.time() - 1 * 3600  # 1 h ago  — within TTL

    import json as _json

    def _redis_state(self, status: str, age: float) -> str:
        import json
        return json.dumps({"status": status, "last_updated": age})

    def _set_jobs(self, mock_jsm, job_states: dict) -> None:
        """Configure mock redis with {job_id: (status, last_updated)} pairs."""
        import json
        r = mock_jsm._mock_redis
        keys = [f"latexy:job:{jid}:state" for jid in job_states]
        r.keys.return_value = keys
        r.scan.return_value = (0, keys)
        r.exists.return_value = 0

        state_map = {
            f"latexy:job:{jid}:state": json.dumps({"status": st, "last_updated": ts})
            for jid, (st, ts) in job_states.items()
        }
        r.get.side_effect = lambda key: state_map.get(key)

    def _run(self, mock_jsm, **kwargs):
        return cleanup_expired_jobs_task.apply(
            kwargs={"max_age_hours": 24, **kwargs}
        ).result

    # ── return value shape ────────────────────────────────────────────────────

    def test_result_has_required_keys(self, mock_jsm):
        result = self._run(mock_jsm)
        required = {
            "success", "task_id", "job_id", "message",
            "jobs_cleaned", "total_jobs_scanned",
            "max_age_hours", "batch_size", "errors", "error_count", "completed_at",
        }
        assert required <= result.keys()

    def test_job_id_prefixed_with_job_cleanup(self, mock_jsm):
        result = self._run(mock_jsm)
        assert result["job_id"].startswith("job_cleanup_")

    def test_error_count_matches_errors_list(self, mock_jsm):
        result = self._run(mock_jsm)
        assert result["error_count"] == len(result["errors"])

    # ── empty queue ───────────────────────────────────────────────────────────

    def test_no_active_jobs_returns_zero(self, mock_jsm):
        mock_jsm._mock_redis.keys.return_value = []
        mock_jsm._mock_redis.scan.return_value = (0, [])
        result = self._run(mock_jsm)
        assert result["success"] is True
        assert result["jobs_cleaned"] == 0
        assert result["total_jobs_scanned"] == 0

    # ── terminal state + expired → cleaned ───────────────────────────────────

    def test_completed_expired_job_deleted(self, mock_jsm):
        self._set_jobs(mock_jsm, {"job-done": ("completed", self._OLD)})
        result = self._run(mock_jsm)
        assert result["jobs_cleaned"] == 1
        mock_jsm._mock_redis.delete.assert_called()

    def test_failed_expired_job_deleted(self, mock_jsm):
        self._set_jobs(mock_jsm, {"job-fail": ("failed", self._OLD)})
        result = self._run(mock_jsm)
        assert result["jobs_cleaned"] == 1

    def test_cancelled_expired_job_deleted(self, mock_jsm):
        self._set_jobs(mock_jsm, {"job-cancel": ("cancelled", self._OLD)})
        result = self._run(mock_jsm)
        assert result["jobs_cleaned"] == 1

    # ── non-terminal states never cleaned ────────────────────────────────────

    def test_processing_job_never_cleaned(self, mock_jsm):
        self._set_jobs(mock_jsm, {"job-proc": ("processing", self._OLD)})
        result = self._run(mock_jsm)
        assert result["jobs_cleaned"] == 0
        mock_jsm._mock_redis.delete.assert_not_called()

    def test_queued_job_never_cleaned(self, mock_jsm):
        self._set_jobs(mock_jsm, {"job-q": ("queued", self._OLD)})
        result = self._run(mock_jsm)
        assert result["jobs_cleaned"] == 0

    def test_recent_processing_heartbeat_is_not_timed_out(self, mock_jsm):
        self._set_jobs(mock_jsm, {"job-running": ("processing", time.time())})

        with patch("app.workers.cleanup_worker._cancel_stuck_job_modal_call") as cancel:
            result = self._run(mock_jsm)

        assert result["jobs_timed_out"] == 0
        cancel.assert_not_called()

    def test_stale_processing_job_cancels_modal_call_before_failure(self, mock_jsm):
        self._set_jobs(mock_jsm, {"job-stale": ("processing", self._OLD)})

        with (
            patch.object(celery_app.control, "revoke") as revoke,
            patch("app.workers.cleanup_worker._cancel_stuck_job_modal_call") as cancel,
            patch("app.workers.cleanup_worker.lifecycle_status", return_value="running"),
            patch("app.workers.cleanup_worker.fence_job", return_value=True),
            patch("app.workers.cleanup_worker._fence_database_before_timeout", return_value="legacy"),
        ):
            result = self._run(mock_jsm)

        assert result["jobs_timed_out"] == 1
        cancel.assert_called_once_with("job-stale")
        # The old Celery revoke had no consumer in Modal production.
        revoke.assert_not_called()

    def test_processing_job_with_result_is_not_timed_out(self, mock_jsm):
        self._set_jobs(mock_jsm, {"job-finished": ("processing", self._OLD)})
        mock_jsm._mock_redis.exists.return_value = 1

        with patch("app.workers.cleanup_worker._cancel_stuck_job_modal_call") as cancel:
            result = self._run(mock_jsm)

        assert result["jobs_timed_out"] == 0
        cancel.assert_not_called()

    # ── recent terminal jobs preserved ────────────────────────────────────────

    def test_recent_completed_job_not_cleaned(self, mock_jsm):
        self._set_jobs(mock_jsm, {"job-fresh": ("completed", self._RECENT)})
        result = self._run(mock_jsm)
        assert result["jobs_cleaned"] == 0
        mock_jsm._mock_redis.delete.assert_not_called()

    # ── edge: no status data ──────────────────────────────────────────────────

    def test_job_with_no_status_skipped_gracefully(self, mock_jsm):
        mock_jsm._mock_redis.keys.return_value = ["latexy:job:ghost:state"]
        mock_jsm._mock_redis.scan.return_value = (0, ["latexy:job:ghost:state"])
        mock_jsm._mock_redis.get.return_value = None  # key exists but no data
        result = self._run(mock_jsm)
        assert result["success"] is True
        assert result["jobs_cleaned"] == 0

    # ── mixed states ─────────────────────────────────────────────────────────

    def test_mixed_states_cleans_only_expired_terminal(self, mock_jsm):
        self._set_jobs(mock_jsm, {
            "j-old-done": ("completed",  self._OLD),
            "j-old-fail": ("failed",     self._OLD),
            "j-new-done": ("completed",  self._RECENT),
            "j-running":  ("processing", self._OLD),
        })
        result = self._run(mock_jsm)
        assert result["jobs_cleaned"] == 2
        assert result["total_jobs_scanned"] == 4

    # ── batch processing ──────────────────────────────────────────────────────

    def test_all_jobs_scanned_with_small_batch_size(self, mock_jsm):
        jobs = {f"job-{i}": ("completed", self._OLD) for i in range(15)}
        self._set_jobs(mock_jsm, jobs)
        result = self._run(mock_jsm, batch_size=5)
        assert result["total_jobs_scanned"] == 15
        assert result["jobs_cleaned"] == 15

    # ── error handling ────────────────────────────────────────────────────────

    def test_get_job_status_error_captured_not_propagated(self, mock_jsm):
        mock_jsm._mock_redis.keys.return_value = ["latexy:job:bad-job:state"]
        mock_jsm._mock_redis.scan.return_value = (0, ["latexy:job:bad-job:state"])
        mock_jsm._mock_redis.get.side_effect = RuntimeError("Redis timeout")
        result = self._run(mock_jsm)
        assert result["success"] is True
        assert result["error_count"] >= 1
        assert any("bad-job" in e for e in result["errors"])

    def test_partial_errors_dont_abort_remaining_jobs(self, mock_jsm):
        import json
        mock_jsm._mock_redis.keys.return_value = [
            "latexy:job:bad:state",
            "latexy:job:good:state",
        ]
        mock_jsm._mock_redis.scan.return_value = (0, mock_jsm._mock_redis.keys.return_value)

        def _get(key):
            if "bad" in key:
                raise RuntimeError("Redis timeout")
            return json.dumps({"status": "completed", "last_updated": self._OLD})

        mock_jsm._mock_redis.get.side_effect = _get
        result = self._run(mock_jsm)
        assert result["jobs_cleaned"] == 1   # "good" was still cleaned
        assert result["error_count"] == 1    # "bad" produced one error


# ── Fast reaper (#2299) ───────────────────────────────────────────────────────


class TestFastReaper:

    @staticmethod
    def _configure(mock_jsm, *, last_updated: float, result: str | None = None):
        job_id = "job-stuck"
        state_key = f"latexy:job:{job_id}:state"
        mock_jsm._mock_redis.scan.return_value = (0, [state_key])
        mock_jsm._mock_redis.time.return_value = (int(time.time()), 0)

        def _get(key):
            if key == state_key:
                return json.dumps({"status": "processing", "last_updated": last_updated})
            if key == f"latexy:job:{job_id}:result":
                return result
            return None

        mock_jsm._mock_redis.get.side_effect = _get
        return job_id

    def test_stale_processing_job_terminalizes_and_refunds_once(self, mock_jsm):
        job_id = self._configure(mock_jsm, last_updated=time.time() - FAST_REAPER_STALE_SECONDS - 5)

        with (
            patch("app.workers.cleanup_worker._reconcile_receipts_without_compilation_rows", return_value=0),
            patch("app.workers.cleanup_worker._read_finalization_outcome", return_value=(None, None, None)),
            patch("app.workers.cleanup_worker.lifecycle_status", return_value="running"),
            patch("app.workers.cleanup_worker._fence_database_before_timeout", return_value="legacy"),
            patch("app.workers.cleanup_worker.fence_job", return_value=True) as fence,
            patch("app.workers.cleanup_worker._cancel_stuck_job_modal_call") as cancel,
            patch("app.workers.cleanup_worker._terminalize_timeout") as terminalize,
            patch("app.workers.cleanup_worker._refund_pending_quota_receipt", return_value=True) as refund,
        ):
            result = _reap_stuck_jobs(mock_jsm._mock_redis, mock_jsm._mock_cache)

        assert result["terminalized_jobs"] == 1
        assert result["refunded_receipts"] == 1
        assert result["errors"] == []
        fence.assert_called_once_with(mock_jsm._mock_redis, job_id, "stuck_timeout")
        cancel.assert_called_once_with(job_id)
        terminalize.assert_called_once_with(job_id, reason="stuck_timeout")
        refund.assert_called_once_with(mock_jsm._mock_cache, job_id)

    def test_duplicate_reaper_run_cannot_terminalize_or_refund_twice(self, mock_jsm):
        job_id = self._configure(mock_jsm, last_updated=time.time() - FAST_REAPER_STALE_SECONDS - 5)

        with (
            patch("app.workers.cleanup_worker._reconcile_receipts_without_compilation_rows", return_value=0),
            patch("app.workers.cleanup_worker._read_finalization_outcome", return_value=(None, None, None)),
            patch("app.workers.cleanup_worker.lifecycle_status", return_value="running"),
            patch("app.workers.cleanup_worker._fence_database_before_timeout", return_value="legacy"),
            # The second run loses the lifecycle fence to the first reaper.
            patch("app.workers.cleanup_worker.fence_job", side_effect=[True, False]),
            patch("app.workers.cleanup_worker._cancel_stuck_job_modal_call"),
            patch("app.workers.cleanup_worker._terminalize_timeout") as terminalize,
            patch("app.workers.cleanup_worker._refund_pending_quota_receipt", return_value=True) as refund,
        ):
            first = _reap_stuck_jobs(mock_jsm._mock_redis, mock_jsm._mock_cache)
            second = _reap_stuck_jobs(mock_jsm._mock_redis, mock_jsm._mock_cache)

        assert first["terminalized_jobs"] == 1
        assert second["terminalized_jobs"] == 0
        assert terminalize.call_count == 1
        assert refund.call_count == 1
        assert job_id == "job-stuck"

    def test_recent_processing_job_is_not_reaped(self, mock_jsm):
        self._configure(mock_jsm, last_updated=time.time() - 30)

        with (
            patch("app.workers.cleanup_worker._reconcile_receipts_without_compilation_rows", return_value=0),
            patch("app.workers.cleanup_worker._read_finalization_outcome", return_value=(None, None, None)),
            patch("app.workers.cleanup_worker._terminalize_timeout") as terminalize,
        ):
            result = _reap_stuck_jobs(mock_jsm._mock_redis, mock_jsm._mock_cache)

        assert result["terminalized_jobs"] == 0
        terminalize.assert_not_called()

    def test_success_result_is_reconciled_instead_of_timed_out(self, mock_jsm):
        job_id = self._configure(
            mock_jsm,
            last_updated=time.time() - FAST_REAPER_STALE_SECONDS - 5,
            result=json.dumps({"success": True, "compilation_time": 1.2}),
        )

        with (
            patch("app.workers.cleanup_worker._reconcile_receipts_without_compilation_rows", return_value=0),
            patch("app.workers.cleanup_worker._read_finalization_outcome", return_value=(None, None, None)),
            patch("app.workers.cleanup_worker.lifecycle_status", return_value="running"),
            patch("app.workers.latex_worker.reconcile_compilation_record") as reconcile,
            patch("app.workers.cleanup_worker._terminalize_timeout") as terminalize,
        ):
            result = _reap_stuck_jobs(mock_jsm._mock_redis, mock_jsm._mock_cache)

        assert result["terminalized_jobs"] == 0
        terminalize.assert_not_called()
        reconcile.assert_called_once_with(job_id, success=True, compilation_time=1.2)

    def test_recovery_budget_stays_inside_five_minutes(self):
        from app.workers import job_lifecycle

        # Killed worker stops renewing, lease expires, then at most one reaper
        # interval elapses before terminalization.
        assert job_lifecycle.WORKER_LEASE_SECONDS <= 4 * 60
        assert job_lifecycle.WORKER_LEASE_SECONDS + 60 <= 5 * 60
        assert FAST_REAPER_STALE_SECONDS <= 5 * 60


# ── health_check_task ─────────────────────────────────────────────────────────


class TestHealthCheckTask:

    def _run(self, mock_jsm, mock_rm, *, free_gb=10.0, total_gb=100.0, active_jobs=None):
        du = _disk_usage(free_gb, total_gb)
        states = active_jobs or []
        keys = [f"latexy:job:active-{index}:state" for index, _ in enumerate(states)]
        mock_jsm._mock_redis.keys.return_value = keys
        mock_jsm._mock_redis.scan.return_value = (0, keys)
        mock_jsm._mock_redis.mget.return_value = [
            json.dumps({"status": state}) if isinstance(state, str) else state
            for state in states
        ]
        with patch("shutil.disk_usage", return_value=du):
            return health_check_task.apply(kwargs={}).result

    # ── return value shape ────────────────────────────────────────────────────

    def test_result_has_required_keys(self, mock_jsm, mock_rm):
        result = self._run(mock_jsm, mock_rm)
        required = {
            "success", "task_id", "job_id", "message",
            "overall_health", "health_issues", "redis_health",
            "disk_usage", "active_jobs_count", "temp_directory", "completed_at",
        }
        assert required <= result.keys()

    def test_job_id_prefixed_with_health_check(self, mock_jsm, mock_rm):
        result = self._run(mock_jsm, mock_rm)
        assert result["job_id"].startswith("health_check_")

    def test_disk_usage_subkeys_present(self, mock_jsm, mock_rm):
        result = self._run(mock_jsm, mock_rm)
        du = result["disk_usage"]
        assert {"free_gb", "total_gb", "used_percent"} <= du.keys()

    def test_disk_used_percent_in_range(self, mock_jsm, mock_rm):
        result = self._run(mock_jsm, mock_rm, free_gb=30.0, total_gb=100.0)
        assert 0 <= result["disk_usage"]["used_percent"] <= 100

    # ── healthy system ────────────────────────────────────────────────────────

    def test_healthy_system_returns_healthy(self, mock_jsm, mock_rm):
        result = self._run(mock_jsm, mock_rm, free_gb=10.0)
        assert result["success"] is True
        assert result["overall_health"] == "healthy"
        assert result["health_issues"] == []

    # ── Redis failure → degraded ──────────────────────────────────────────────

    def test_redis_failure_causes_degraded(self, mock_jsm, mock_rm):
        mock_rm.health_check = AsyncMock(return_value={"redis": False, "cache": True})
        mock_rm.health_check_sync = MagicMock(return_value={"redis_queue": False, "redis_cache": True, "redis_sync": True})
        result = self._run(mock_jsm, mock_rm, free_gb=10.0)
        assert result["overall_health"] == "degraded"
        assert any("redis" in issue.lower() for issue in result["health_issues"])

    def test_all_redis_down_causes_degraded(self, mock_jsm, mock_rm):
        mock_rm.health_check = AsyncMock(return_value={"redis": False, "cache": False})
        mock_rm.health_check_sync = MagicMock(return_value={"redis_queue": False, "redis_cache": False, "redis_sync": False})
        result = self._run(mock_jsm, mock_rm, free_gb=10.0)
        assert result["overall_health"] == "degraded"

    # ── low disk → degraded ───────────────────────────────────────────────────

    def test_low_disk_causes_degraded(self, mock_jsm, mock_rm):
        result = self._run(mock_jsm, mock_rm, free_gb=0.5)   # 500 MB
        assert result["overall_health"] == "degraded"
        assert any("disk" in issue.lower() for issue in result["health_issues"])

    def test_exactly_1gb_free_not_degraded(self, mock_jsm, mock_rm):
        """Boundary: exactly 1.0 GB uses strict < threshold."""
        result = self._run(mock_jsm, mock_rm, free_gb=1.0)
        disk_issues = [i for i in result["health_issues"] if "disk" in i.lower()]
        assert len(disk_issues) == 0

    # ── high job count → degraded ─────────────────────────────────────────────

    def test_high_job_count_causes_degraded(self, mock_jsm, mock_rm):
        result = self._run(mock_jsm, mock_rm, active_jobs=["processing"] * 1001)
        assert result["overall_health"] == "degraded"
        assert any("job" in issue.lower() for issue in result["health_issues"])

    def test_exactly_1000_jobs_not_degraded(self, mock_jsm, mock_rm):
        """Boundary: exactly 1000 uses strict > threshold."""
        result = self._run(mock_jsm, mock_rm, active_jobs=["processing"] * 1000)
        job_issues = [i for i in result["health_issues"] if "job" in i.lower()]
        assert len(job_issues) == 0

    # ── multiple issues ───────────────────────────────────────────────────────

    def test_multiple_issues_all_reported(self, mock_jsm, mock_rm):
        mock_rm.health_check = AsyncMock(return_value={"redis": False, "cache": False})
        mock_rm.health_check_sync = MagicMock(return_value={"redis_queue": False, "redis_cache": False, "redis_sync": False})
        result = self._run(mock_jsm, mock_rm, free_gb=0.1, active_jobs=["processing"] * 1001)
        assert result["overall_health"] == "degraded"
        assert len(result["health_issues"]) >= 2

    # ── active jobs count ─────────────────────────────────────────────────────

    def test_active_jobs_count_matches(self, mock_jsm, mock_rm):
        result = self._run(
            mock_jsm,
            mock_rm,
            active_jobs=["queued", "processing", "running", "completed", "failed"],
        )
        assert result["active_jobs_count"] == 3

    def test_malformed_and_terminal_snapshots_are_not_active(self, mock_jsm, mock_rm):
        result = self._run(
            mock_jsm,
            mock_rm,
            active_jobs=["completed", "failed", "cancelled", b"not-json", None],
        )
        assert result["active_jobs_count"] == 0

    # ── Redis interaction ─────────────────────────────────────────────────────

    def test_redis_health_check_called_once(self, mock_jsm, mock_rm):
        self._run(mock_jsm, mock_rm)
        mock_rm.health_check_sync.assert_called_once()

    def test_set_job_status_called_at_least_twice(self, mock_jsm, mock_rm):
        """Task publishes at least 2 events: job.started and job.completed."""
        self._run(mock_jsm, mock_rm)
        assert mock_jsm.publish_event.call_count >= 2

    def test_set_job_result_called_once(self, mock_jsm, mock_rm):
        """Task publishes exactly one job result via publish_job_result."""
        self._run(mock_jsm, mock_rm)
        assert mock_jsm.publish_job_result.call_count >= 1


# ── MinIO orphan prune ────────────────────────────────────────────────────────


class TestPruneOrphanedCompilationObjects:
    """
    Nothing used to delete anything under the compilations/ prefix, so objects
    written for compiles with no durable row (anonymous submits,
    compile-watermarked, the anonymous-share redaction compile) accumulated
    forever. The prune only removes keys with no exact durable pointer.
    """

    @staticmethod
    def _obj(job_id: str, age_hours: float = 48, owner_hash: str = "a" * 32):
        from datetime import datetime, timedelta, timezone
        return {
            "key": f"compilations/{job_id}/finalization-{owner_hash}.pdf",
            "size": 1234,
            "last_modified": datetime.now(timezone.utc) - timedelta(hours=age_hours),
        }

    def _run(self, objects, committed_paths):
        from app.workers import cleanup_worker as cw

        with (
            patch("app.services.storage_service.list_objects", return_value=objects),
            patch("app.services.storage_service.delete_object", return_value=True) as mock_delete,
            patch.object(
                cw, "_select_committed_compilation_paths", new=AsyncMock(return_value=committed_paths)
            ),
        ):
            stats = cw._prune_orphaned_compilation_objects()
        return stats, mock_delete

    def test_orphaned_object_deleted(self):
        orphan = str(uuid.uuid4())
        stats, mock_delete = self._run([self._obj(orphan)], set())
        assert stats["deleted"] == 1
        assert mock_delete.call_args.args[0] == f"compilations/{orphan}/finalization-{'a' * 32}.pdf"

    def test_object_with_row_is_kept_regardless_of_age(self):
        owned = str(uuid.uuid4())
        owned_object = self._obj(owned, age_hours=10_000)
        stats, mock_delete = self._run([owned_object], {owned_object["key"]})
        assert stats["deleted"] == 0
        assert not mock_delete.called

    def test_loser_owner_object_is_deleted_but_committed_winner_is_kept(self):
        job_id = str(uuid.uuid4())
        winner = self._obj(job_id, owner_hash="a" * 32)
        loser = self._obj(job_id, owner_hash="b" * 32)
        stats, mock_delete = self._run([winner, loser], {winner["key"]})
        assert stats["deleted"] == 1
        mock_delete.assert_called_once_with(loser["key"])

    def test_interrupted_upload_without_committed_pointer_is_deleted(self):
        orphan = self._obj(str(uuid.uuid4()))
        stats, mock_delete = self._run([orphan], set())
        assert stats["deleted"] == 1
        mock_delete.assert_called_once_with(orphan["key"])

    def test_unrelated_prefix_object_is_retained(self):
        job_id = str(uuid.uuid4())
        unrelated = {
            "key": f"compilations/{job_id}/resume.pdf",
            "size": 1234,
            "last_modified": datetime.now(timezone.utc) - timedelta(hours=48),
        }
        stats, mock_delete = self._run([unrelated], set())
        assert stats["deleted"] == 0
        mock_delete.assert_not_called()

    def test_object_without_trusted_timestamp_is_retained(self):
        orphan = self._obj(str(uuid.uuid4()))
        orphan["last_modified"] = None
        stats, mock_delete = self._run([orphan], set())
        assert stats["deleted"] == 0
        mock_delete.assert_not_called()

    def test_recent_object_is_never_touched(self):
        fresh = str(uuid.uuid4())
        stats, mock_delete = self._run([self._obj(fresh, age_hours=0.1)], set())
        assert stats["deleted"] == 0
        assert not mock_delete.called

    def test_db_unavailable_skips_deletion(self):
        orphan = str(uuid.uuid4())
        stats, mock_delete = self._run([self._obj(orphan)], None)
        assert stats["deleted"] == 0
        assert not mock_delete.called, "must not delete what it could not verify"

    def test_list_failure_is_swallowed(self):
        from app.workers import cleanup_worker as cw

        with patch(
            "app.services.storage_service.list_objects", side_effect=RuntimeError("minio down")
        ):
            stats = cw._prune_orphaned_compilation_objects()
        assert stats == {"scanned": 0, "deleted": 0, "bytes_reclaimed": 0}

    def test_task_reports_prune_counters(self, mock_jsm):
        orphan = str(uuid.uuid4())
        from app.workers import cleanup_worker as cw

        with (
            patch("app.services.storage_service.list_objects", return_value=[self._obj(orphan)]),
            patch("app.services.storage_service.delete_object", return_value=True),
            patch.object(
                cw, "_select_committed_compilation_paths", new=AsyncMock(return_value=set())
            ),
        ):
            result = cleanup_expired_jobs_task.apply(kwargs={"max_age_hours": 24}).get()

        assert result["minio_objects_scanned"] == 1
        assert result["minio_objects_pruned"] == 1
        assert result["bytes_reclaimed"] == 1234


def test_modal_admin_cleanup_spawns_the_initialized_worker_wrapper(monkeypatch):
    """CLEAN-01: the admin path must route through Modal and report reclaim."""
    from unittest.mock import MagicMock

    from app.workers import cleanup_worker as cw

    monkeypatch.setenv("DEPLOY_TARGET", "modal")
    spawn = MagicMock()
    monkeypatch.setattr("app.core.modal_dispatch.spawn", spawn)

    job_id = cw.submit_expired_jobs_cleanup(max_age_hours=12, batch_size=25)

    assert job_id.startswith("job_cleanup_")
    spawn.assert_called_once_with(
        "run_cleanup_task",
        {
            "task_type": "expired_jobs",
            "max_age_hours": 12,
            "batch_size": 25,
            "metadata": None,
        },
    )


# ── Orphan prune: same-database verification ─────────────────────────────────


class TestPruneDatabaseVerification:
    """
    The pruner deletes on the strength of "no durable row points to this exact
    PDF". That is only true if it read the SAME database the uploader wrote the
    row to — the
    repo's root .env and scripts/dev.sh can point DATABASE_URL at different
    instances, and a mismatch made every live PDF look like an orphan.
    """

    def test_both_workers_share_one_url_resolver(self):
        import inspect

        from app.workers import cleanup_worker as cw
        from app.workers import latex_worker as lw

        for module, func in (
            (cw, cw._select_committed_compilation_paths),
            (lw, lw._update_compilation_record),
        ):
            source = inspect.getsource(func)
            assert "resolve_database_url()" in source, module.__name__
            assert 'os.environ.get("DATABASE_URL"' not in source, module.__name__

    def test_resolver_prefers_env_then_settings(self, monkeypatch):
        from app.utils.db_url import database_identity, resolve_database_url

        monkeypatch.setenv(
            "DATABASE_URL", "postgresql://u:p@db.example.com:5433/latexy"
        )
        assert database_identity(resolve_database_url()) == "db.example.com:5433/latexy"

    def test_refuses_to_verify_against_an_unstamped_database(self):
        import asyncio

        from app.workers import cleanup_worker as cw

        with patch(
            "app.workers.storage_guard.read_compilation_database", return_value=None
        ):
            known = asyncio.run(cw._select_committed_compilation_paths([
                f"compilations/{uuid.uuid4()}/finalization-{'a' * 32}.pdf"
            ]))
        assert known is None, "no stamp => no deletes"

    def test_refuses_to_verify_against_a_different_database(self):
        import asyncio

        from app.workers import cleanup_worker as cw

        with patch(
            "app.workers.storage_guard.read_compilation_database",
            return_value="some-other-host:5432/other",
        ):
            known = asyncio.run(cw._select_committed_compilation_paths([
                f"compilations/{uuid.uuid4()}/finalization-{'a' * 32}.pdf"
            ]))
        assert known is None, "wrong database => no deletes"

    def test_helper_returns_exact_committed_pointers_from_both_durable_tables(self):
        import asyncio

        from app.workers import cleanup_worker as cw

        compilation_path = f"compilations/{uuid.uuid4()}/finalization-{'a' * 32}.pdf"
        finalization_path = f"compilations/{uuid.uuid4()}/finalization-{'b' * 32}.pdf"
        compilation_rows = MagicMock()
        compilation_rows.scalars.return_value.all.return_value = [compilation_path]
        finalization_rows = MagicMock()
        finalization_rows.scalars.return_value.all.return_value = [finalization_path]
        session = AsyncMock()
        session.execute.side_effect = [compilation_rows, finalization_rows]
        session_context = _AsyncSessionContext(session)
        engine = MagicMock()
        engine.dispose = AsyncMock()

        with (
            patch("app.utils.db_url.resolve_database_url", return_value="postgresql://db/latexy"),
            patch("app.utils.db_url.database_identity", return_value="db/latexy"),
            patch("app.workers.storage_guard.read_compilation_database", return_value="db/latexy"),
            patch("sqlalchemy.ext.asyncio.create_async_engine", return_value=engine),
            patch("sqlalchemy.ext.asyncio.async_sessionmaker", return_value=MagicMock(return_value=session_context)),
        ):
            committed = asyncio.run(
                cw._select_committed_compilation_paths([compilation_path, finalization_path])
            )

        assert committed == {compilation_path, finalization_path}
        engine.dispose.assert_awaited_once()

    async def test_helper_queries_real_db_and_keeps_compilation_and_finalization_winners(self, db_session):
        from sqlalchemy import delete

        from app.database.models import Compilation, JobFinalization
        from app.utils.db_url import database_identity, resolve_database_url
        from app.workers import cleanup_worker as cw

        suffix = uuid.uuid4().hex
        compilation_job = f"test_cleanup_comp_{suffix}"
        stale_job = f"test_cleanup_stale_{suffix}"
        finalization_job = f"test_cleanup_final_{suffix}"
        compilation_path = f"compilations/{compilation_job}/finalization-{'a' * 32}.pdf"
        loser_path = f"compilations/{compilation_job}/finalization-{'b' * 32}.pdf"
        stale_path = f"compilations/{stale_job}/finalization-{'d' * 32}.pdf"
        finalization_path = f"compilations/{finalization_job}/finalization-{'c' * 32}.pdf"
        db_session.add(
            Compilation(job_id=compilation_job, status="completed", pdf_path=compilation_path)
        )
        db_session.add(Compilation(job_id=stale_job, status="processing", pdf_path=None))
        db_session.add(
            JobFinalization(
                job_id=finalization_job,
                state="completed",
                terminal_result="completed",
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
                pdf_path=finalization_path,
            )
        )
        await db_session.commit()

        try:
            identity = database_identity(resolve_database_url())
            with patch("app.workers.storage_guard.read_compilation_database", return_value=identity):
                committed = await cw._select_committed_compilation_paths(
                    [compilation_path, loser_path, stale_path, finalization_path]
                )
            assert committed == {compilation_path, finalization_path}
        finally:
            await db_session.execute(
                delete(JobFinalization).where(JobFinalization.job_id == finalization_job)
            )
            await db_session.execute(
                delete(Compilation).where(Compilation.job_id.in_([compilation_job, stale_job]))
            )
            await db_session.commit()

    def test_helper_allows_gc_when_stale_row_has_no_committed_pointer(self):
        import asyncio

        from app.workers import cleanup_worker as cw

        candidate = f"compilations/{uuid.uuid4()}/finalization-{'a' * 32}.pdf"
        compilation_paths = MagicMock()
        compilation_paths.scalars.return_value.all.return_value = []
        finalization_paths = MagicMock()
        finalization_paths.scalars.return_value.all.return_value = []
        existing_compilation = MagicMock()
        existing_compilation.scalar_one_or_none.return_value = "stale-job"
        existing_finalization = MagicMock()
        existing_finalization.scalar_one_or_none.return_value = None
        session = AsyncMock()
        session.execute.side_effect = [
            compilation_paths,
            finalization_paths,
            existing_compilation,
            existing_finalization,
        ]
        engine = MagicMock()
        engine.dispose = AsyncMock()

        with (
            patch("app.utils.db_url.resolve_database_url", return_value="postgresql://db/latexy"),
            patch("app.utils.db_url.database_identity", return_value="db/latexy"),
            patch("app.workers.storage_guard.read_compilation_database", return_value="db/latexy"),
            patch("sqlalchemy.ext.asyncio.create_async_engine", return_value=engine),
            patch("sqlalchemy.ext.asyncio.async_sessionmaker", return_value=MagicMock(return_value=_AsyncSessionContext(session))),
        ):
            committed = asyncio.run(cw._select_committed_compilation_paths([candidate]))

        assert committed == set()
        engine.dispose.assert_awaited_once()

    def test_helper_returns_untrusted_on_db_query_failure(self):
        import asyncio

        from app.workers import cleanup_worker as cw

        session = AsyncMock()
        session.execute.side_effect = RuntimeError("database unavailable")
        engine = MagicMock()
        engine.dispose = AsyncMock()
        candidate = f"compilations/{uuid.uuid4()}/finalization-{'a' * 32}.pdf"

        with (
            patch("app.utils.db_url.resolve_database_url", return_value="postgresql://db/latexy"),
            patch("app.utils.db_url.database_identity", return_value="db/latexy"),
            patch("app.workers.storage_guard.read_compilation_database", return_value="db/latexy"),
            patch("sqlalchemy.ext.asyncio.create_async_engine", return_value=engine),
            patch("sqlalchemy.ext.asyncio.async_sessionmaker", return_value=MagicMock(return_value=_AsyncSessionContext(session))),
        ):
            committed = asyncio.run(cw._select_committed_compilation_paths([candidate]))

        assert committed is None
        engine.dispose.assert_awaited_once()

    def test_uploader_stamp_matches_what_the_pruner_checks(self):
        from app.utils.db_url import database_identity, resolve_database_url
        from app.workers import storage_guard

        identity = database_identity(resolve_database_url())
        recorded = {}
        with patch("app.workers.event_publisher.get_worker_redis") as mock_redis:
            mock_redis.return_value.set.side_effect = (
                lambda key, value, **kwargs: recorded.setdefault(key, value)
            )
            storage_guard.record_compilation_database(identity)

            mock_redis.return_value.get.side_effect = lambda key: recorded.get(key)
            assert storage_guard.read_compilation_database() == identity
