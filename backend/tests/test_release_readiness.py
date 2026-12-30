"""Release probes must withdraw an instance when a required service fails."""

from unittest.mock import Mock

from fastapi.testclient import TestClient

from app import main


def test_readiness_withdraws_instance_after_redis_disconnect(monkeypatch):
    redis = Mock()
    redis.ping.side_effect = ConnectionError("QA simulated broker outage")
    monkeypatch.setattr(main, "get_redis", lambda: redis)
    response = TestClient(main.app).get("/ready")
    assert response.json()["redis"] == "disconnected"
    assert response.status_code == 503


def test_diagnostic_settings_redact_provider_tokens():
    from app.core.config import Settings

    sentinel = "synthetic-qa-provider-token"
    settings = Settings(_env_file=None, maas_api_key=sentinel)
    assert sentinel not in str(settings.safe_dict())
