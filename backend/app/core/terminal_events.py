"""Atomic, exactly-once publication of terminal job events.

A job has exactly one terminal event (``job.completed``, ``job.failed`` or
``job.cancelled``).  The worker publisher and the API cancellation path both
claim the same per-job marker before they allocate a sequence.  Whichever caller
wins the marker appends the stream entry and publishes the live message inside
one Lua script, so the sequence and the stream entry always agree and a second
terminal attempt is suppressed instead of producing a duplicate or an inverted
sequence.

The marker deliberately lives outside the lifecycle hash: legacy/ownerless jobs
have no lifecycle record, but their cancellation still needs the exactly-once
guarantee.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Optional

# Terminal event types share the one-shot marker.  Content/auxiliary events are
# intentionally not included: they may be published before or after the
# terminal event according to the lifecycle gate.
TERMINAL_EVENT_TYPES = frozenset({"job.completed", "job.failed", "job.cancelled"})


def terminal_event_key(job_id: str) -> str:
    """Return the per-job marker that reserves the single terminal event."""
    return f"latexy:job:{job_id}:terminal-event"


# KEYS: sequence counter, stream, terminal marker, pub/sub channel.
# ARGV: ttl, event JSON, event id.
PUBLISH_CANCEL_TERMINAL_SCRIPT = r"""
if not redis.call('SET', KEYS[3], 'job.cancelled', 'NX', 'EX', ARGV[1]) then
  return {'', '0', ''}
end
local event = cjson.decode(ARGV[2])
local sequence = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], ARGV[1])
event['sequence'] = sequence
local payload = cjson.encode(event)
local stream_id = redis.call(
  'XADD', KEYS[2], 'MAXLEN', '~', 1000, '*',
  'payload', payload,
  'type', 'job.cancelled',
  'sequence', tostring(sequence),
  'event_id', ARGV[3]
)
redis.call('EXPIRE', KEYS[2], ARGV[1])
redis.call('PUBLISH', KEYS[4], cjson.encode({type = 'event', event = event, stream_id = stream_id}))
return {stream_id, tostring(sequence), payload}
"""


async def publish_cancel_terminal_async(
    redis_client: Any,
    job_id: str,
    *,
    reason: str = "Cancelled by user",
    ttl: int = 86400,
) -> Optional[str]:
    """Publish the one ``job.cancelled`` terminal event for *job_id*.

    Returns the Redis Stream entry id, or ``None`` when another publisher
    already reserved the terminal event.  The caller must have linearized the
    cancellation in durable storage before invoking this helper.
    """
    event_id = str(uuid.uuid4())
    event = {
        "event_id": event_id,
        "job_id": job_id,
        "timestamp": time.time(),
        "type": "job.cancelled",
        "reason": reason,
        "stage": "cancelled",
        "percent": 100,
    }
    result = await redis_client.eval(
        PUBLISH_CANCEL_TERMINAL_SCRIPT,
        4,
        f"latexy:job:{job_id}:seq",
        f"latexy:stream:{job_id}",
        terminal_event_key(job_id),
        f"latexy:events:{job_id}",
        str(ttl),
        json.dumps(event),
        event_id,
    )
    if not result:
        return None
    entry_id = result[0]
    if isinstance(entry_id, bytes):
        entry_id = entry_id.decode("utf-8")
    return str(entry_id) if entry_id else None
