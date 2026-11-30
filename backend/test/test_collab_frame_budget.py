"""General collaboration frame budget (issue #2313, WSE-07)."""

from __future__ import annotations

from app.services import collab_manager as collab


def test_frame_budget_bounds_frame_count_and_recovers_after_window(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(collab.time, "monotonic", lambda: now[0])
    collab.reset_collab_frame_budget("socket-a")
    try:
        assert all(
            collab.collab_frame_budget_allowed("socket-a", 10)
            for _ in range(collab._COLLAB_FRAMES_PER_WINDOW)
        )
        assert collab.collab_frame_budget_allowed("socket-a", 10) is False

        now[0] += collab._COLLAB_FRAME_WINDOW_SECONDS + 0.1
        assert collab.collab_frame_budget_allowed("socket-a", 10) is True
    finally:
        collab.reset_collab_frame_budget("socket-a")


def test_frame_budget_bounds_bytes_even_below_the_frame_count(monkeypatch):
    now = [2000.0]
    monkeypatch.setattr(collab.time, "monotonic", lambda: now[0])
    collab.reset_collab_frame_budget("socket-b")
    try:
        per_frame = collab._COLLAB_BYTES_PER_WINDOW // 4
        assert collab.collab_frame_budget_allowed("socket-b", per_frame)
        assert collab.collab_frame_budget_allowed("socket-b", per_frame)
        assert collab.collab_frame_budget_allowed("socket-b", per_frame)
        assert collab.collab_frame_budget_allowed("socket-b", per_frame + 1) is False
    finally:
        collab.reset_collab_frame_budget("socket-b")


def test_frame_budget_is_per_connection(monkeypatch):
    now = [3000.0]
    monkeypatch.setattr(collab.time, "monotonic", lambda: now[0])
    collab.reset_collab_frame_budget("socket-c")
    collab.reset_collab_frame_budget("socket-d")
    try:
        for _ in range(collab._COLLAB_FRAMES_PER_WINDOW):
            assert collab.collab_frame_budget_allowed("socket-c", 10)
        assert collab.collab_frame_budget_allowed("socket-c", 10) is False
        assert collab.collab_frame_budget_allowed("socket-d", 10) is True
    finally:
        collab.reset_collab_frame_budget("socket-c")
        collab.reset_collab_frame_budget("socket-d")
