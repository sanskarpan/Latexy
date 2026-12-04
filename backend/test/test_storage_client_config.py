"""Storage client timeout bounds for the remote R2 bucket."""

from app.services import storage_service


def test_storage_client_bounds_remote_stalls(monkeypatch):
    monkeypatch.setattr(storage_service, "_client", None)

    client = storage_service._get_client()
    config = client.meta.config

    assert config.connect_timeout == 3
    assert config.read_timeout == 6
    assert config.max_pool_connections == 32
    assert config.retries == {"mode": "standard", "total_max_attempts": 5}
