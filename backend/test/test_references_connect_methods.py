"""References connect endpoints stay POST-only for the UI contract (#2320)."""

from __future__ import annotations

from app.core.api_surface import operations
from app.main import app


def _methods(path: str) -> set[str]:
    app.openapi()  # Resolve lazy included routers before walking the table.
    return {operation.method for operation in operations(app) if operation.path == path}


def test_references_connect_routes_are_post_only():
    assert _methods("/zotero/connect") == {"POST"}
    assert _methods("/mendeley/connect") == {"POST"}


async def test_references_connect_rejects_get(client):
    for path in ("/zotero/connect", "/mendeley/connect"):
        response = await client.get(path)
        assert response.status_code == 405, (path, response.status_code)


async def test_references_connect_requires_authentication(client):
    for path in ("/zotero/connect", "/mendeley/connect"):
        response = await client.post(path)
        assert response.status_code == 401, (path, response.status_code)
