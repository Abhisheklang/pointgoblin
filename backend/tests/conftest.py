"""Shared fixtures. Tests run on SQLite with the in memory event bus."""

import os

os.environ["DATABASE_URL"] = "sqlite:///./test_pointgoblin.db"
os.environ["EVENT_BUS"] = "memory"
os.environ["RATE_LIMIT_ENABLED"] = "false"
os.environ["JWT_SECRET"] = "test-secret-for-local-tests-0123456789"

import pytest
from fastapi.testclient import TestClient

from app import models
from app.database import engine, init_db


@pytest.fixture(autouse=True)
def clean_db():
    models.Base.metadata.drop_all(bind=engine)
    init_db()
    _clear_process_state()
    yield
    _clear_process_state()
    models.Base.metadata.drop_all(bind=engine)


def _clear_process_state():
    """Reset bus, limiter and socket globals between tests (T2)."""
    from app import ws as ws_mod
    from app.events import bus
    from app.rate_limit import limiter

    if hasattr(bus, "_presence"):
        bus._presence.clear()
    if hasattr(bus, "_tickets"):
        bus._tickets.clear()
    if hasattr(bus, "_versions"):
        bus._versions.clear()
    if hasattr(bus, "_subs"):
        bus._subs.clear()
    limiter._memory.clear()
    ws_mod._presence_refs.clear()
    ws_mod._pending_broadcasts.clear()
    ws_mod._dirty_broadcasts.clear()


@pytest.fixture()
def client() -> TestClient:
    return TestClient(__import__("app.main", fromlist=["app"]).app)


def register_host(client: TestClient, email: str = "host@example.com") -> dict:
    response = client.post(
        "/api/auth/register",
        json={"email": email, "name": "Harriet Host", "password": "password123"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def auth_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def make_room(client: TestClient, token: str) -> dict:
    response = client.post(
        "/api/rooms", json={"name": "Sprint 24 planning"}, headers=auth_headers(token)
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture()
def host_and_room(client: TestClient) -> tuple[dict, dict]:
    host = register_host(client)
    room = make_room(client, host["access_token"])
    return host, room


def ws_url(client: TestClient, code: str, token: str) -> str:
    """Exchange a session token for a single use websocket ticket (H7)."""
    response = client.post(
        "/api/auth/ws-ticket", json={"room_code": code}, headers=auth_headers(token)
    )
    assert response.status_code == 200, response.text
    return f"/ws/rooms/{code}?ticket={response.json()['ticket']}"
