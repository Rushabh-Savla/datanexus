"""Progress streams restore a persisted snapshot for reconnecting clients."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.core.redis_client import get_redis
from app.core.security import create_access_token
from app.curation.services.progress_service import ProgressPublisher
from app.main import app


@pytest.mark.parametrize("path", ["/ws/v1/jobs/", "/ws/jobs/"])
def test_progress_reconnection_restores_job_snapshot(path):
    job_id = str(uuid4())
    path += job_id + ("/progress" if path == "/ws/jobs/" else "")
    connection = get_redis()
    event = {"type": "progress_snapshot", "accepted": 3}
    publisher = ProgressPublisher(connection)
    token = create_access_token({"sub": "qa-progress"})
    try:
        publisher.publish(job_id, event)
        with TestClient(app) as client:
            with pytest.raises(WebSocketDisconnect) as denied:
                with client.websocket_connect(path):
                    pass
            assert denied.value.code == 4401
            for _ in range(2):
                with client.websocket_connect(path, params={"token": token}) as socket:
                    assert socket.receive_json() == event
    finally:
        connection.delete(f"job:{job_id}:progress")
