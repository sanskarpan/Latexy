"""Server-side analytics vocabulary (#2318 AS-09).

Authenticated clients must not be able to create arbitrary ``usage_analytics``
actions or feature labels through the generic tracking endpoints.
"""

from __future__ import annotations

from httpx import AsyncClient


async def test_generic_track_rejects_an_unknown_action(
    client: AsyncClient,
    auth_headers: dict,
):
    response = await client.post(
        "/analytics/track",
        json={"event_type": "attacker.poison.12345", "metadata": {"feature": "x"}},
        headers=auth_headers,
    )
    assert response.status_code == 422


async def test_generic_track_accepts_an_allowlisted_action(
    client: AsyncClient,
    auth_headers: dict,
):
    response = await client.post(
        "/analytics/track",
        json={"event_type": "signup", "metadata": {"surface": "auth"}},
        headers=auth_headers,
    )
    assert response.status_code == 201


async def test_feature_usage_rejects_an_unknown_feature(
    client: AsyncClient,
    auth_headers: dict,
):
    response = await client.post(
        "/analytics/track/feature-usage?feature=arbitrary%20label",
        headers=auth_headers,
    )
    assert response.status_code == 422


async def test_feature_usage_accepts_shipped_and_registry_labels(
    client: AsyncClient,
    auth_headers: dict,
):
    for label in ("compile", "optimize", "ai_optimization", "cover_letter_generation", "d06"):
        response = await client.post(
            f"/analytics/track/feature-usage?feature={label}",
            headers=auth_headers,
        )
        assert response.status_code == 201, label
