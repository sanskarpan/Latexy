"""Server-Timing separates handler time from the network/edge floor."""

import re

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.middleware.server_timing import ServerTimingMiddleware


def _client() -> TestClient:
    app = FastAPI()
    app.add_middleware(ServerTimingMiddleware)

    @app.get("/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    return TestClient(app, raise_server_exceptions=False)


def test_server_timing_header_is_numeric():
    response = _client().get("/ping")

    assert response.status_code == 200
    header = response.headers["server-timing"]
    match = re.fullmatch(r"app;dur=([0-9]+\.[0-9]+)", header)
    assert match is not None
    assert float(match.group(1)) >= 0


def test_server_timing_header_is_present_on_handled_errors():
    response = _client().get("/missing")

    assert response.status_code == 404
    assert response.headers["server-timing"].startswith("app;dur=")
