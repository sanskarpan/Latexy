"""Add a `Server-Timing: app;dur=...` header to HTTP responses.

The value measures the API handler time from request receipt to the start of
the response. It deliberately excludes the network/edge time, so operators can
separate the Modal/Vercel edge floor from application cost in production.
"""

from __future__ import annotations

import time

from starlette.datastructures import MutableHeaders


class ServerTimingMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()

        async def send_with_timing(message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                duration_ms = (time.perf_counter() - started) * 1000
                headers.append("server-timing", f"app;dur={duration_ms:.1f}")
                message["headers"] = headers.raw
            await send(message)

        await self.app(scope, receive, send_with_timing)
