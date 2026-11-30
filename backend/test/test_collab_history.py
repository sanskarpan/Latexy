"""Regression tests for bounded, snapshot-backed Yjs collaboration history.

Issue #2298: the room update list was capped at 500 entries and old operations
were dropped with LTRIM, so a long room or a late joiner received a truncated
document.  These tests use the isolated test Redis (DB 15) and a real Yjs
implementation to prove that:

* a room with >1,000 updates reconstructs completely for a late joiner;
* catch-up uses the client's state vector and is bounded by the snapshot tail;
* a restart replays from the persisted snapshot;
* concurrent editors do not lose operations during compaction;
* the room-size guard refuses writes without truncating history.
"""

from __future__ import annotations

import asyncio
import base64
import uuid
from unittest.mock import AsyncMock

from pycrdt import Doc, Text

from app.core.redis import get_redis_client
from app.services import collab_manager
from app.services.collab_manager import (
    COLLAB_COMPACT_LOG_ENTRIES,
    MSG_PERMISSION_DENIED,
    MSG_SYNC,
    SYNC_STEP1,
    SYNC_STEP2,
    CollabPersistResult,
    CollabRoom,
    _build_replay_update,
    _compact_room,
    _decode_stored_updates,
    _decode_varbuffer,
    _doc_key,
    _encode_varbuffer,
    _encode_varuint,
    _lock_key,
    _persist_update,
    _read_room_state,
    _send_catchup,
    _seq_key,
    _updates_key,
    handle_collab_message,
)


def _room_id() -> str:
    return f"test-collab-{uuid.uuid4().hex}"


def _keys(resume_id: str) -> list[str]:
    return [
        _updates_key(resume_id),
        _doc_key(resume_id),
        _seq_key(resume_id),
        _lock_key(resume_id),
    ]


async def _clear(resume_id: str) -> None:
    redis = await get_redis_client()
    await redis.delete(*_keys(resume_id))


def _sync_step1(state_vector: bytes = b"") -> bytes:
    return (
        _encode_varuint(MSG_SYNC)
        + _encode_varuint(SYNC_STEP1)
        + _encode_varbuffer(state_vector)
    )


def _sync_update(update: bytes) -> bytes:
    return (
        _encode_varuint(MSG_SYNC)
        + _encode_varuint(2)
        + _encode_varbuffer(update)
    )


def _apply_frames(frames: list[bytes]) -> Doc:
    doc = Doc()
    for frame in frames:
        assert frame[0] == MSG_SYNC
        assert frame[1] == SYNC_STEP2
        update, _ = _decode_varbuffer(frame, 2)
        doc.apply_update(update)
    return doc


async def _catchup(resume_id: str, state_vector: bytes = b"") -> list[bytes]:
    room = CollabRoom(resume_id)
    websocket = AsyncMock()
    await room.add("late-joiner", websocket, {"role": "viewer"})
    await _send_catchup(resume_id, "late-joiner", room, state_vector)
    return [call.args[0] for call in websocket.send_bytes.call_args_list]


async def _insert_text(
    resume_id: str,
    doc: Doc,
    text: Text,
    value: str,
    *,
    at: int | None = None,
) -> bytes:
    """Append one real Yjs update to the room and return it."""
    state = doc.get_state()
    text.insert(len(text.to_py()) if at is None else at, value)
    update = doc.get_update(state)
    result = await _persist_update(resume_id, update)
    assert result is CollabPersistResult.STORED
    return update


async def test_long_room_reconstructs_full_document_for_late_joiner() -> None:
    """>1,000 updates must not truncate; catch-up is one bounded replay."""
    resume_id = _room_id()
    await _clear(resume_id)
    redis = await get_redis_client()

    server = Doc()
    text = server.get("text", type=Text)
    for index in range(1_200):
        await _insert_text(resume_id, server, text, "x")
        if index % 250 == 0:
            # The tail never approaches the old 500-update truncation cap.
            assert await redis.llen(_updates_key(resume_id)) <= COLLAB_COMPACT_LOG_ENTRIES

    snapshot = await redis.hget(_doc_key(resume_id), "snapshot")
    assert snapshot
    assert await redis.llen(_updates_key(resume_id)) <= COLLAB_COMPACT_LOG_ENTRIES

    frames = await _catchup(resume_id)
    assert len(frames) == 1  # bounded replay, not one frame per stored update
    client = _apply_frames(frames)
    assert client.get("text", type=Text).to_py() == "x" * 1_200


async def test_late_join_replays_only_missing_operations_from_state_vector() -> None:
    """A client that already has part of the document receives only the delta."""
    resume_id = _room_id()
    await _clear(resume_id)

    server = Doc()
    text = server.get("text", type=Text)
    client = Doc()
    client_text = client.get("text", type=Text)

    for index in range(400):
        update = await _insert_text(resume_id, server, text, "y")
        if index < 250:
            client.apply_update(update)

    assert client_text.to_py() == "y" * 250
    redis = await get_redis_client()
    snapshot, _, raw_entries = await _read_room_state(redis, resume_id)
    updates = [update for _, update in _decode_stored_updates(raw_entries)]

    # The delta for the partial client is non-empty; a client whose state
    # vector already covers the room receives nothing new.
    assert _build_replay_update(snapshot, updates, client.get_state())
    assert _build_replay_update(snapshot, updates, server.get_state()) == b"\x00\x00"

    frames = await _catchup(resume_id, client.get_state())
    assert len(frames) == 1
    replay, _ = _decode_varbuffer(frames[0], 2)
    client.apply_update(replay)
    assert client_text.to_py() == "y" * 400
    assert client.get_state() == server.get_state()


async def test_restart_replays_document_from_persisted_snapshot() -> None:
    """A fresh process can rebuild the document from Redis after a restart."""
    resume_id = _room_id()
    await _clear(resume_id)
    redis = await get_redis_client()

    server = Doc()
    text = server.get("text", type=Text)
    for _ in range(250):
        await _insert_text(resume_id, server, text, "z")

    assert await _compact_room(resume_id) is True
    assert await redis.llen(_updates_key(resume_id)) == 0
    assert await redis.hget(_doc_key(resume_id), "snapshot")

    # Drop the tail entirely: the snapshot alone is the restart recovery path.
    await redis.delete(_updates_key(resume_id), _seq_key(resume_id))
    frames = await _catchup(resume_id)
    client = _apply_frames(frames)
    assert client.get("text", type=Text).to_py() == "z" * 250


async def test_concurrent_edits_survive_compaction_without_loss() -> None:
    """Interleaved writers from two clients all reach the compacted snapshot."""
    resume_id = _room_id()
    await _clear(resume_id)

    left = Doc()
    left_text = left.get("text", type=Text)
    right = Doc()
    right_text = right.get("text", type=Text)
    server = Doc()
    server_text = server.get("text", type=Text)

    updates: list[tuple[bytes, bytes]] = []
    for _ in range(150):
        left_state, right_state = left.get_state(), right.get_state()
        left_text.insert(len(left_text.to_py()), "a")
        right_text.insert(0, "b")
        updates.append((left.get_update(left_state), right.get_update(right_state)))

    # Both writers persist concurrently; the Lua append keeps sequence numbers
    # atomic and compaction must not drop either stream.
    ordered = [update for pair in updates for update in pair]
    results = await asyncio.gather(
        *(_persist_update(resume_id, update) for update in ordered)
    )
    assert all(result is CollabPersistResult.STORED for result in results)

    assert await _compact_room(resume_id) is True
    frames = await _catchup(resume_id)
    replayed = _apply_frames(frames)
    replayed_text = replayed.get("text", type=Text).to_py()
    assert replayed_text.count("a") == 150
    assert replayed_text.count("b") == 150

    # A reference document that applies every update in the original
    # per-client order must converge on the same CRDT state.
    for update in ordered:
        server.apply_update(update)
    assert replayed.get_state() == server.get_state()
    assert replayed_text == server_text.to_py()


async def test_out_of_order_concurrent_append_is_not_dropped_by_compaction() -> None:
    """A dependent update that lands before its predecessor must survive.

    Concurrent Lua appends can reach Redis in an order where u2 depends on a
    struct in u1 that was not appended yet.  A snapshot built by applying the
    tail to a Y.Doc would hold u2 as a pending struct and omit it; the raw
    merge used by compaction must keep it until the client integrates u1.
    """
    resume_id = _room_id()
    await _clear(resume_id)

    source = Doc()
    text = source.get("text", type=Text)
    state = source.get_state()
    text.insert(0, "abc")
    first = source.get_update(state)
    state = source.get_state()
    text.insert(3, "def")
    second = source.get_update(state)  # depends on the "abc" struct

    assert await _persist_update(resume_id, second) is CollabPersistResult.STORED
    assert await _persist_update(resume_id, first) is CollabPersistResult.STORED
    assert await _compact_room(resume_id) is True

    frames = await _catchup(resume_id)
    client = _apply_frames(frames)
    assert client.get("text", type=Text).to_py() == "abcdef"


async def test_room_size_guard_refuses_writes_without_truncating(monkeypatch) -> None:
    """The hard room budget rejects a write instead of dropping old history."""
    resume_id = _room_id()
    await _clear(resume_id)
    redis = await get_redis_client()

    monkeypatch.setattr(collab_manager, "COLLAB_MAX_ROOM_BYTES", 256)

    source = Doc()
    source_text = source.get("text", type=Text)
    source_text.insert(0, "large " * 200)
    oversized_update = source.get_update()

    room = CollabRoom(resume_id)
    sender = AsyncMock()
    peer = AsyncMock()
    await room.add("editor", sender, {"role": "editor"})
    await room.add("peer", peer, {"role": "editor"})

    await handle_collab_message(
        resume_id,
        "editor",
        _sync_update(oversized_update),
        room,
    )

    payload, _ = _decode_varbuffer(sender.send_bytes.call_args[0][0], 1)
    assert sender.send_bytes.call_args[0][0][0] == MSG_PERMISSION_DENIED
    assert b"document_too_large" in payload
    peer.send_bytes.assert_not_called()
    assert await redis.llen(_updates_key(resume_id)) == 0


async def test_legacy_unversioned_update_list_is_still_replayed() -> None:
    """Deploying this change must not discard a room written by the old code."""
    resume_id = _room_id()
    await _clear(resume_id)
    redis = await get_redis_client()

    source = Doc()
    source_text = source.get("text", type=Text)
    source_text.insert(0, "legacy document")
    # Old writers stored bare base64 entries with no sequence prefix.
    await redis.rpush(
        _updates_key(resume_id),
        base64.b64encode(source.get_update()).decode("ascii"),
    )

    frames = await _catchup(resume_id)
    client = _apply_frames(frames)
    assert client.get("text", type=Text).to_py() == "legacy document"


async def test_empty_room_still_answers_sync_with_noop_update() -> None:
    resume_id = _room_id()
    await _clear(resume_id)

    frames = await _catchup(resume_id)
    assert len(frames) == 1
    update, _ = _decode_varbuffer(frames[0], 2)
    assert update == collab_manager._EMPTY_YJS_UPDATE


async def test_sync_step1_with_corrupt_state_vector_falls_back_to_full_replay() -> None:
    """A malformed client state vector cannot break the catch-up handshake."""
    resume_id = _room_id()
    await _clear(resume_id)

    server = Doc()
    text = server.get("text", type=Text)
    text.insert(0, "recoverable")
    assert (
        await _persist_update(resume_id, server.get_update())
        is CollabPersistResult.STORED
    )

    frames = await _catchup(resume_id, b"\xff\xff\xff\xff")
    client = _apply_frames(frames)
    assert client.get("text", type=Text).to_py() == "recoverable"


def test_compacted_snapshot_is_a_real_yjs_update() -> None:
    """Guard the storage format: snapshots must merge/apply as Yjs updates."""
    source = Doc()
    text = source.get("text", type=Text)
    first_state = source.get_state()
    text.insert(0, "hello")
    first = source.get_update(first_state)
    second_state = source.get_state()
    text.insert(5, " world")
    second = source.get_update(second_state)

    merged = collab_manager._merge_room_updates(None, [first, second])
    replay = Doc()
    replay.apply_update(merged)
    assert replay.get("text", type=Text).to_py() == "hello world"
    assert replay.get_state() == source.get_state()


def test_legacy_update_without_sequence_is_accepted_by_the_replay_reader() -> None:
    split = collab_manager._split_update_entry(base64.b64encode(b"legacy").decode())
    assert split == (0, base64.b64encode(b"legacy").decode())
