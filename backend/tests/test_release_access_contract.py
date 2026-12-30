"""Exercise the protected public and compatibility operations through FastAPI."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app


OPERATIONS = json.loads(
    (Path(__file__).parent / "data" / "protected_operations.json").read_text()
)


@pytest.mark.parametrize(
    "method,path,operation", OPERATIONS, ids=[item[2] for item in OPERATIONS]
)
def test_anonymous_request(method, path, operation):
    with TestClient(app) as client:
        response = client.request(method, path)
    assert response.status_code == 401, operation
    assert response.headers.get("www-authenticate", "").lower() == "bearer", operation
