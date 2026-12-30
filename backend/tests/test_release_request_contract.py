"""Check declared required fields and role restrictions at the HTTP boundary."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.core.permissions import get_current_user
from app.core.security import create_access_token
from app.main import app


CASES = json.loads((Path(__file__).parent / "data" / "request_contracts.json").read_text())


@pytest.fixture
def client(monkeypatch, case):
    role = "ANNOTATOR" if case["kind"] == "role" else "SUPER_ADMIN"
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user,
        lambda: SimpleNamespace(role=role, id=1, username="fixture", is_active=True),
    )
    token = create_access_token({"sub": "fixture"})
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        yield client


@pytest.mark.parametrize("case", CASES, ids=lambda c: " ".join(
    c[k] for k in ("kind", "method", "template", "field")
))
def test_request_contract(case, client):
    headers = {"X-Device-Token": "qa-device"} if case["path"].endswith("/annotation-activity/sync") else {}
    params = {case["field"]: case["value"]} if "limit" in case else {}
    response = client.request(case["method"], case["path"], json={}, headers=headers, params=params)
    if case["kind"] == "role":
        assert response.status_code == 403
        assert "ANNOTATOR" in response.json()["detail"]
    else:
        assert response.status_code == 422
        errors = response.json()["detail"]
        if "limit" in case:
            assert any(error["loc"] == ["query", case["field"]] for error in errors)
            return
        if headers:
            assert errors == "Invalid activity batch"
            return
        assert any(
            error["loc"] == ["body", case["field"]] and error["type"] == "missing"
            for error in errors
        )
