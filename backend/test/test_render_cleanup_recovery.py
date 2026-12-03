"""The optional bounded artifact sweep cannot abort ordinary job recovery."""
from unittest.mock import MagicMock

from app.workers.cleanup_worker import _prune_render_artifacts


def test_unavailable_sweep_lock_defers_without_aborting_cleanup():
    redis = MagicMock()
    redis.set.side_effect = ConnectionError("Redis unavailable")
    assert _prune_render_artifacts(redis) == {"scanned": 0, "deleted": 0, "protected": 0}
    redis.eval.assert_not_called()


def test_failed_lock_release_preserves_successful_sweep(monkeypatch):
    from app.services.render_engine import retention

    async def sweep(**kwargs):
        return {"scanned": 3, "deleted": 1, "protected": 2, "next_cursor": None}

    monkeypatch.setattr(retention, "sweep_artifacts", sweep)
    redis = MagicMock()
    redis.get.return_value = None
    redis.eval.side_effect = ConnectionError("Redis unavailable")
    assert _prune_render_artifacts(redis) == {"scanned": 3, "deleted": 1, "protected": 2}


def test_render_sweep_is_bounded_and_persists_the_resume_cursor(monkeypatch):
    from app.services.render_engine import retention
    from app.workers.cleanup_worker import RENDER_ARTIFACT_SWEEP_LIMIT

    captured = {}

    async def sweep(**kwargs):
        captured.update(kwargs)
        return {"scanned": 3, "deleted": 1, "protected": 2, "next_cursor": "next-page"}

    monkeypatch.setattr(retention, "sweep_artifacts", sweep)
    redis = MagicMock()
    redis.get.return_value = None
    assert _prune_render_artifacts(redis) == {"scanned": 3, "deleted": 1, "protected": 2}
    assert captured["limit"] == RENDER_ARTIFACT_SWEEP_LIMIT
    assert captured["limit"] <= 128
    redis.set.assert_any_call(
        "latexy:render-artifact-gc:cursor", "next-page", ex=7 * 86400
    )
