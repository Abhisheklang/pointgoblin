"""Lane A audit fixes: one regression test per finding group."""

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jwt
import pytest
from conftest import auth_headers, register_host, ws_url
from pydantic import ValidationError

BACKEND_DIR = Path(__file__).resolve().parent.parent


def _room_with_story(client, host_and_room):
    host, room = host_and_room
    code = room["room"]["code"]
    headers = auth_headers(host["access_token"])
    response = client.post(f"/api/rooms/{code}/stories", json={"title": "Story"}, headers=headers)
    assert response.status_code == 201, response.text
    return host, code, headers


def _join(client, code, name="Gus Guest"):
    response = client.post("/api/rooms/join", json={"code": code, "name": name})
    assert response.status_code == 200, response.text
    return response.json()


# H1 and M4: secret strength and bounded settings


@pytest.mark.parametrize("secret", ["", "short", "a" * 40, "abcdabcdabcdabcdabcdabcdabcdabcd"])
def test_weak_jwt_secret_rejected_in_production(secret):
    from app.config import Settings

    with pytest.raises(ValidationError):
        Settings(jwt_secret=secret)


def test_jwt_algorithm_and_enums_are_pinned():
    from app.config import Settings

    strong = "x9f2kq7mz4pv8wd3hn6rt5by1cj0sga"
    with pytest.raises(ValidationError):
        Settings(jwt_secret=strong, jwt_algorithm="HS512")
    with pytest.raises(ValidationError):
        Settings(jwt_secret=strong, event_bus="kafka")
    with pytest.raises(ValidationError):
        Settings(jwt_secret=strong, environment="staging")
    with pytest.raises(ValidationError):
        Settings(jwt_secret=strong, subscription_queue_maxsize=0)
    with pytest.raises(ValidationError):
        Settings(jwt_secret=strong, presence_ttl_seconds=0)
    with pytest.raises(ValidationError):
        Settings(jwt_secret=strong, cors_origins=["*"])
    with pytest.raises(ValidationError):
        Settings(jwt_secret=strong, forwarded_allow_ips="*")


# M1: claim validation fails closed


def _signed(payload):
    from app.config import get_settings

    return jwt.encode(payload, get_settings().jwt_secret, algorithm="HS256")


def test_unknown_scope_and_missing_claims_are_401(client, host_and_room):
    _host, code, _headers = _room_with_story(client, host_and_room)
    now = time.time()
    base = {"sub": "someone", "name": "Sue", "room": "", "iat": now, "exp": now + 600}
    for payload in (
        {**base, "scope": "admin"},
        {**base, "scope": "user", "name": ""},
        {k: v for k, v in {**base, "scope": "user"}.items() if k != "name"},
        {**base, "scope": "guest", "room": code, "sub": "guest:OTHER1:abc"},
        {**base, "scope": "user", "room": code},
    ):
        response = client.get(f"/api/rooms/{code}", headers=auth_headers(_signed(payload)))
        assert response.status_code == 401, payload


def test_deleted_user_token_is_401(client):
    host = register_host(client, email="gone@example.com")
    from app import repositories
    from app.database import SessionLocal

    db = SessionLocal()
    user = repositories.get_user_by_email(db, "gone@example.com")
    db.delete(user)
    db.commit()
    db.close()
    response = client.post(
        "/api/rooms", json={"name": "Nope"}, headers=auth_headers(host["access_token"])
    )
    assert response.status_code == 401


# H7: ws ticket contract


def test_ws_ticket_single_use_ping_ack_and_my_vote(client, host_and_room):
    host, code, headers = _room_with_story(client, host_and_room)
    guest = _join(client, code)
    url = ws_url(client, code, guest["access_token"])
    with client.websocket_connect(url) as socket:
        you = json.loads(socket.receive_text())
        assert you["type"] == "you"
        assert you["my_vote"] is None
        socket.send_text(json.dumps({"action": "ping"}))
        frames = []
        socket.send_text(json.dumps({"action": "vote", "value": "8"}))
        for _ in range(12):
            frame = json.loads(socket.receive_text())
            frames.append(frame)
            if frame.get("type") == "ack":
                break
        assert {"type": "pong"} in frames
        ack = [f for f in frames if f.get("type") == "ack"][0]
        assert ack["action"] == "vote"
        assert ack["my_vote"] == "8"
    # The same ticket cannot connect twice.
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(url) as socket:
            socket.receive_text()
    assert excinfo.value.code == 4401
    # A fresh ticket restores my_vote in the you frame.
    with client.websocket_connect(ws_url(client, code, guest["access_token"])) as socket:
        you = json.loads(socket.receive_text())
        assert you["my_vote"] == "8"
        assert you["story_id"]


def test_ws_ticket_bound_to_room(client, host_and_room):
    host, code, headers = _room_with_story(client, host_and_room)
    other = client.post("/api/rooms", json={"name": "Other"}, headers=headers).json()
    ticket = ws_url(client, code, host["access_token"]).split("ticket=", 1)[1]
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(
            f"/ws/rooms/{other['room']['code']}?ticket={ticket}"
        ) as socket:
            socket.receive_text()
    assert excinfo.value.code == 4401


# H2: guest stuffing cap at join and vote


def test_participant_cap_at_join_and_vote(client, host_and_room, monkeypatch):
    from app.config import get_settings

    host, code, headers = _room_with_story(client, host_and_room)
    # Host already holds one seat.
    monkeypatch.setattr(get_settings(), "max_participants_per_room", 2)
    guest = _join(client, code, name="First Guest")
    refused = client.post("/api/rooms/join", json={"code": code, "name": "Second Guest"})
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "room_full"
    # The seated guest can vote; a directly minted unseated identity cannot.
    voted = client.post(
        f"/api/rooms/{code}/vote", json={"value": "5"}, headers=auth_headers(guest["access_token"])
    )
    assert voted.status_code == 200
    from app.security import create_guest_token

    stuffed = create_guest_token(code, "Stuffed")
    refused_vote = client.post(
        f"/api/rooms/{code}/vote", json={"value": "5"}, headers=auth_headers(stuffed)
    )
    assert refused_vote.status_code == 403
    state = client.get(f"/api/rooms/{code}", headers=headers).json()
    assert state["round"]["vote_count"] == 1


# H3: frame limiter counts binary and oversized, duplicate socket cap


def test_binary_and_oversized_frames_count_against_limiter(client, host_and_room, monkeypatch):
    from app.config import get_settings

    host, code, headers = _room_with_story(client, host_and_room)
    guest = _join(client, code)
    monkeypatch.setattr(get_settings(), "ws_message_rate_limit", 2)
    with client.websocket_connect(ws_url(client, code, guest["access_token"])) as socket:
        socket.receive_text()
        socket.send_bytes(b"\x00\x01binary")
        socket.send_text("x" * (70 * 1024))
        socket.send_text(json.dumps({"action": "vote", "value": "5"}))
        time.sleep(0.4)
    state = client.get(f"/api/rooms/{code}", headers=headers).json()
    assert state["round"]["vote_count"] == 0


def test_duplicate_socket_cap(client, host_and_room, monkeypatch):
    from starlette.websockets import WebSocketDisconnect

    from app.config import get_settings

    host, code, _headers = _room_with_story(client, host_and_room)
    guest = _join(client, code)
    monkeypatch.setattr(get_settings(), "ws_max_sockets_per_participant", 1)
    with client.websocket_connect(ws_url(client, code, guest["access_token"])) as socket:
        socket.receive_text()
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect(ws_url(client, code, guest["access_token"])) as dup:
                dup.receive_text()
        assert excinfo.value.code == 4429


# H4 and M7: races and revealed reactivation


def test_vote_racing_reveal_never_lands_after_reveal(client, host_and_room):
    from app import repositories, services
    from app.database import SessionLocal
    from app.errors import AppError
    from app.security import decode_token

    host, code, _headers = _room_with_story(client, host_and_room)
    guest = _join(client, code)
    host_actor = decode_token(host["access_token"])
    guest_actor = decode_token(guest["access_token"])
    errors = []

    def work(fn, actor):
        db = SessionLocal()
        try:
            room = services.require_room(db, code)
            fn(db, room, actor)
        except AppError as exc:
            errors.append(exc)
        finally:
            db.close()

    threads = [
        threading.Thread(
            target=work,
            args=(lambda db, room, a: services.cast_vote(db, room, a, "5"), guest_actor),
        ),
        threading.Thread(target=work, args=(services.reveal_votes, host_actor)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    db = SessionLocal()
    room = repositories.get_room_by_code(db, code)
    story = repositories.get_active_story(db, room.id)
    assert story.status == "revealed"
    votes = repositories.list_votes(db, story.id)
    db.close()
    # Either the vote beat the reveal and is counted, or it was refused.
    assert len(votes) in (0, 1)
    if not votes:
        assert errors


def test_reactivating_revealed_story_clears_old_votes(client, host_and_room):
    host, code, headers = _room_with_story(client, host_and_room)
    guest = _join(client, code)
    client.post(
        f"/api/rooms/{code}/vote", json={"value": "8"}, headers=auth_headers(guest["access_token"])
    )
    revealed = client.post(f"/api/rooms/{code}/reveal", headers=headers).json()
    story_id = revealed["round"]["story_id"]
    state = client.post(f"/api/rooms/{code}/stories/{story_id}/activate", headers=headers).json()
    assert state["round"]["revealed"] is False
    assert state["round"]["vote_count"] == 0


# H5: Redis failure after commit is not a 500


def test_broadcast_failure_after_commit_still_returns_state(client, host_and_room, monkeypatch):
    from app.events import bus

    host, code, headers = _room_with_story(client, host_and_room)

    async def failing_publish(channel, payload):
        raise ConnectionError("redis down")

    monkeypatch.setattr(bus, "publish", failing_publish)
    response = client.post(f"/api/rooms/{code}/vote", json={"value": "3"}, headers=headers)
    assert response.status_code == 200
    assert response.json()["round"]["vote_count"] == 1
    assert response.json()["degraded"] is True
    assert response.json()["you"]["my_vote"] == "3"


# H6: oracle and read rate limit


def test_room_oracle_answers_match(client, host_and_room):
    host, code, _headers = _room_with_story(client, host_and_room)
    stranger = register_host(client, email="prober@example.com")
    existing = client.get(f"/api/rooms/{code}", headers=auth_headers(stranger["access_token"]))
    missing = client.get("/api/rooms/ZZZZZZ", headers=auth_headers(stranger["access_token"]))
    assert existing.status_code == missing.status_code == 404
    assert existing.json() == missing.json()


def test_get_room_is_rate_limited(client, host_and_room, monkeypatch):
    from app.config import get_settings

    host, code, headers = _room_with_story(client, host_and_room)
    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "room_mutation_rate_limit", 2)
    assert client.get(f"/api/rooms/{code}", headers=headers).status_code == 200
    assert client.get(f"/api/rooms/{code}", headers=headers).status_code == 200
    assert client.get(f"/api/rooms/{code}", headers=headers).status_code == 429


def test_join_per_room_rate_limit(client, host_and_room, monkeypatch):
    from app.config import get_settings

    _host, code, _headers = _room_with_story(client, host_and_room)
    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "auth_rate_limit", 100)
    monkeypatch.setattr(settings, "join_room_rate_limit", 2)
    assert client.post("/api/rooms/join", json={"code": code, "name": "A"}).status_code == 200
    assert client.post("/api/rooms/join", json={"code": code, "name": "B"}).status_code == 200
    assert client.post("/api/rooms/join", json={"code": code, "name": "C"}).status_code == 429


# M2: per account login limit


def test_login_per_account_rate_limit(client, monkeypatch):
    from app.config import get_settings

    register_host(client, email="target@example.com")
    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "auth_rate_limit", 100)
    monkeypatch.setattr(settings, "login_account_rate_limit", 2)
    for _ in range(2):
        response = client.post(
            "/api/auth/login",
            json={"email": "target@example.com", "password": "wrong-password"},
        )
        assert response.status_code == 401
    response = client.post(
        "/api/auth/login", json={"email": "target@example.com", "password": "wrong-password"}
    )
    assert response.status_code == 429


# M3: limiter memory eviction


def test_memory_limiter_evicts_expired_keys(monkeypatch):
    import threading as threading_mod

    from app.config import get_settings
    from app.rate_limit import RateLimiter

    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
    limiter = RateLimiter.__new__(RateLimiter)
    limiter._memory = {f"old-{n}": [time.time() - 3600] for n in range(50)}
    limiter._lock = threading_mod.Lock()
    limiter._last_prune = 0.0
    limiter.degraded = False
    limiter._redis = None
    limiter.check("fresh-key", 5)
    assert len(limiter._memory) == 1


# M8: room code collision retry


def test_room_code_collision_retries(client, host_and_room, monkeypatch):
    from app import repositories
    from app.database import SessionLocal

    host, room = host_and_room
    existing_code = room["room"]["code"]
    codes = iter([existing_code, "ZZZZ22"])
    monkeypatch.setattr(repositories, "generate_room_code", lambda db: next(codes))
    db = SessionLocal()
    created = repositories.create_room(db, "Collision room", None)
    assert created.code == "ZZZZ22"
    db.close()


def test_room_code_alphabet_has_no_ambiguous_characters():
    from app import repositories
    from app.database import SessionLocal

    db = SessionLocal()
    for _ in range(50):
        code = repositories.generate_room_code(db)
        assert not set(code) & set("0O1I")
    db.close()


# M9 and M10: blank names, impersonation, password echo


def test_blank_names_and_host_impersonation(client, host_and_room):
    _host, code, headers = _room_with_story(client, host_and_room)
    assert (
        client.post(
            "/api/auth/register",
            json={"email": "blank@example.com", "name": "   ", "password": "password123"},
        ).status_code
        == 422
    )
    assert client.post("/api/rooms", json={"name": "  "}, headers=headers).status_code == 422
    assert client.post("/api/rooms/join", json={"code": code, "name": " "}).status_code == 422
    impersonator = client.post("/api/rooms/join", json={"code": code, "name": "harriet host"})
    assert impersonator.status_code == 400
    invalid = client.post(
        "/api/rooms/join",
        json={"code": code, "name": "Gus"},
        headers={"Authorization": "Bearer not-a-token"},
    )
    assert invalid.status_code == 401


def test_validation_errors_do_not_echo_passwords(client):
    secret = "distinctive-password-value"
    response = client.post(
        "/api/auth/register",
        json={"email": "not-an-email", "name": "Nia", "password": secret},
    )
    assert response.status_code == 422
    assert secret not in response.text
    assert response.json()["error"]["code"] == "validation_error"


def test_error_shapes_and_headers(client, host_and_room):
    missing = client.get("/api/nope")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"
    assert missing.headers["cache-control"] == "no-store"
    assert missing.headers["x-content-type-options"] == "nosniff"
    wrong_method = client.put("/api/rooms")
    assert wrong_method.status_code == 405
    assert wrong_method.json()["error"]["code"] == "method_not_allowed"


# M11: logs scrubbed


def test_register_log_has_no_email(client, caplog):
    with caplog.at_level("INFO"):
        register_host(client, email="quiet@example.com")
    assert "quiet@example.com" not in caplog.text


def test_redis_url_redaction():
    from app.events import redact_url

    assert redact_url("redis://user:secretpw@redis.internal:6379/0") == (
        "redis://redis.internal:6379"
    )


# M12 and M5: health and degradation


def test_health_reports_degraded_bus(client, monkeypatch):
    from app.events import bus

    healthy = client.get("/health")
    assert healthy.status_code == 200
    assert healthy.json()["status"] == "ok"
    monkeypatch.setattr(bus, "degraded", True)
    degraded = client.get("/health")
    assert degraded.status_code == 200
    assert degraded.json()["status"] == "degraded"
    assert degraded.json()["degraded"] is True


# M16: lifecycle and quotas


def test_logout_and_password_change_revoke_tokens(client):
    host = register_host(client, email="revoke@example.com")
    headers = auth_headers(host["access_token"])
    assert client.post("/api/auth/logout", headers=headers).status_code == 200
    assert client.post("/api/rooms", json={"name": "Nope"}, headers=headers).status_code == 401

    login = client.post(
        "/api/auth/login", json={"email": "revoke@example.com", "password": "password123"}
    ).json()
    headers = auth_headers(login["access_token"])
    changed = client.post(
        "/api/auth/password",
        json={"current_password": "password123", "new_password": "new-password-456"},
        headers=headers,
    )
    assert changed.status_code == 200, changed.text
    assert client.post("/api/rooms", json={"name": "Nope"}, headers=headers).status_code == 401
    fresh = auth_headers(changed.json()["access_token"])
    assert client.post("/api/rooms", json={"name": "Works"}, headers=fresh).status_code == 201


def test_account_delete_room_delete_kick_and_retract(client, host_and_room):
    host, code, headers = _room_with_story(client, host_and_room)
    guest = _join(client, code)
    guest_headers = auth_headers(guest["access_token"])
    client.post(f"/api/rooms/{code}/vote", json={"value": "5"}, headers=guest_headers)
    retracted = client.delete(f"/api/rooms/{code}/vote", headers=guest_headers)
    assert retracted.json()["round"]["vote_count"] == 0
    client.post(f"/api/rooms/{code}/vote", json={"value": "5"}, headers=guest_headers)
    with client.websocket_connect(ws_url(client, code, guest["access_token"])) as socket:
        you = json.loads(socket.receive_text())
    kicked = client.delete(f"/api/rooms/{code}/participants/{you['id']}", headers=headers)
    assert kicked.status_code == 200, kicked.text
    assert client.get(f"/api/rooms/{code}", headers=guest_headers).status_code == 401
    assert client.delete(f"/api/rooms/{code}", headers=headers).status_code == 200
    assert client.get(f"/api/rooms/{code}", headers=headers).status_code == 404
    deleted = client.request(
        "DELETE", "/api/auth/account", json={"password": "password123"}, headers=headers
    )
    assert deleted.status_code == 200
    assert client.post("/api/rooms", json={"name": "Nope"}, headers=headers).status_code == 401


def test_story_edit_and_delete(client, host_and_room):
    host, code, headers = _room_with_story(client, host_and_room)
    state = client.get(f"/api/rooms/{code}", headers=headers).json()
    story_id = state["stories"][0]["id"]
    edited = client.patch(
        f"/api/rooms/{code}/stories/{story_id}", json={"title": "Renamed"}, headers=headers
    )
    assert edited.json()["stories"][0]["title"] == "Renamed"
    deleted = client.delete(f"/api/rooms/{code}/stories/{story_id}", headers=headers)
    assert deleted.json()["stories"] == []
    assert deleted.json()["round"] is None


def test_room_quota_and_expiry(client, host_and_room, monkeypatch):
    from app import repositories
    from app.config import get_settings
    from app.database import SessionLocal

    host, code, headers = _room_with_story(client, host_and_room)
    monkeypatch.setattr(get_settings(), "max_rooms_per_user", 1)
    refused = client.post("/api/rooms", json={"name": "Second"}, headers=headers)
    assert refused.status_code == 403
    monkeypatch.setattr(get_settings(), "max_rooms_per_user", 100)
    db = SessionLocal()
    room = repositories.get_room_by_code(db, code)
    room.created_at = datetime.now(UTC) - timedelta(days=365)
    db.commit()
    db.close()
    assert client.get(f"/api/rooms/{code}", headers=headers).status_code == 404


# L1 and L2: agreement denominator and display ids


def test_agreement_counts_pass_votes(client, host_and_room):
    host, code, headers = _room_with_story(client, host_and_room)
    first = _join(client, code, name="One")
    second = _join(client, code, name="Two")
    client.post(f"/api/rooms/{code}/vote", json={"value": "5"}, headers=headers)
    client.post(
        f"/api/rooms/{code}/vote",
        json={"value": "pass"},
        headers=auth_headers(first["access_token"]),
    )
    client.post(
        f"/api/rooms/{code}/vote",
        json={"value": "pass"},
        headers=auth_headers(second["access_token"]),
    )
    results = client.post(f"/api/rooms/{code}/reveal", headers=headers).json()["round"]["results"]
    assert results["agreement"] == 33
    assert results["numeric_agreement"] == 100
    assert results["empty"] is False


def test_display_id_is_room_scoped():
    from app.events import display_id

    assert display_id("user-1", "ABC234") != display_id("user-1", "XYZ789")
    assert len(display_id("user-1", "ABC234")) == 32


def test_state_version_increases(client, host_and_room):
    host, code, headers = _room_with_story(client, host_and_room)
    first = client.get(f"/api/rooms/{code}", headers=headers).json()
    second = client.get(f"/api/rooms/{code}", headers=headers).json()
    assert second["version"] > first["version"]


# M14, L5 and version agreement


def test_dockerfile_runs_non_root_with_limits():
    dockerfile = (BACKEND_DIR / "Dockerfile").read_text()
    assert "USER pointgoblin" in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert "--ws-max-size 65536" in dockerfile
    assert '"*"' not in dockerfile
    assert "FORWARDED_ALLOW_IPS" in dockerfile


def test_versions_and_pinned_dependencies_agree():
    import tomllib

    pyproject = tomllib.loads((BACKEND_DIR / "pyproject.toml").read_text())
    assert pyproject["project"]["version"] == "1.1.1"
    from app.main import app

    assert app.version == "1.1.1"
    requirements = [
        line.strip()
        for line in (BACKEND_DIR / "requirements.txt").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert all("==" in line for line in requirements)
    assert sorted(requirements) == sorted(pyproject["project"]["dependencies"])


def test_env_example_documents_every_setting():
    from app.config import Settings

    example = (BACKEND_DIR / ".env.example").read_text()
    for name in Settings.model_fields:
        assert f"{name.upper()}=" in example, name


def test_presence_rejects_foreign_types():
    import asyncio

    from app.events import RedisBus

    class FakeRedis:
        def __init__(self):
            self.store = {
                "presence:ROOM99:good": json.dumps({"name": "Alice", "is_host": True}),
                "presence:ROOM99:bad": json.dumps({"name": {"x": 1}, "is_host": "yes"}),
            }

        async def scan_iter(self, match=None):
            for key in list(self.store):
                yield key

        async def mget(self, keys):
            return [self.store.get(key) for key in keys]

    async def run():
        bus = RedisBus.__new__(RedisBus)
        bus._redis = FakeRedis()
        people = await bus.get_presence("ROOM99")
        assert [person["name"] for person in people] == ["Alice"]

    asyncio.run(run())


def test_lifespan_startup_and_health(client):
    from fastapi.testclient import TestClient

    with TestClient(client.app) as started:
        response = started.get("/health")
        assert response.status_code == 200
        assert response.json()["database"] == "ok"
