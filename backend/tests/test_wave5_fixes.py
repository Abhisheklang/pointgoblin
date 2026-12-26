"""Wave 5 suspect verdict fixes: regression tests for the proven findings."""

import pytest
from conftest import auth_headers, ws_url


def _register_stranger(client, email="stranger@example.com"):
    response = client.post(
        "/api/auth/register",
        json={"email": email, "name": "Stranger B", "password": "password123"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _host_with_story(client, host_and_room):
    host, room = host_and_room
    code = room["room"]["code"]
    headers = auth_headers(host["access_token"])
    response = client.post(
        f"/api/rooms/{code}/stories", json={"title": "Story One"}, headers=headers
    )
    assert response.status_code == 201, response.text
    return host, code, headers


# ---- SEC6: user tokens need room membership ----


def test_sec6_non_member_user_cannot_read_room(client, host_and_room):
    _host, code, _headers = _host_with_story(client, host_and_room)
    stranger = _register_stranger(client)
    response = client.get(f"/api/rooms/{code}", headers=auth_headers(stranger["access_token"]))
    # Same 404 as a missing room: no existence oracle (H6).
    assert response.status_code == 404


def test_sec6_non_member_user_cannot_vote(client, host_and_room):
    host, code, headers = _host_with_story(client, host_and_room)
    stranger = _register_stranger(client)
    response = client.post(
        f"/api/rooms/{code}/vote",
        json={"value": "5"},
        headers=auth_headers(stranger["access_token"]),
    )
    assert response.status_code == 404
    state = client.get(f"/api/rooms/{code}", headers=headers).json()
    assert state["round"]["vote_count"] == 0


def test_sec6_non_member_user_websocket_is_refused(client, host_and_room):
    _host, code, _headers = _host_with_story(client, host_and_room)
    stranger = _register_stranger(client)
    # No ticket is issued to a non-member, and the refusal is the same
    # 404 a missing room gets (H6, H7).
    response = client.post(
        "/api/auth/ws-ticket",
        json={"room_code": code},
        headers=auth_headers(stranger["access_token"]),
    )
    assert response.status_code == 404
    missing = client.post(
        "/api/auth/ws-ticket",
        json={"room_code": "ZZZZZZ"},
        headers=auth_headers(stranger["access_token"]),
    )
    assert missing.status_code == 404


def test_sec6_member_user_can_read_and_vote(client, host_and_room):
    _host, code, _headers = _host_with_story(client, host_and_room)
    member = _register_stranger(client, email="member@example.com")
    # Joining while signed in records the membership.
    joined = client.post(
        "/api/rooms/join",
        json={"code": code, "name": "Stranger B"},
        headers=auth_headers(member["access_token"]),
    )
    assert joined.status_code == 200, joined.text
    headers = auth_headers(member["access_token"])
    state = client.get(f"/api/rooms/{code}", headers=headers)
    assert state.status_code == 200
    voted = client.post(f"/api/rooms/{code}/vote", json={"value": "5"}, headers=headers)
    assert voted.status_code == 200
    assert voted.json()["round"]["vote_count"] == 1


def test_sec6_host_still_reads_and_votes_and_reveal_stays_host_only(client, host_and_room):
    host, code, headers = _host_with_story(client, host_and_room)
    assert client.get(f"/api/rooms/{code}", headers=headers).status_code == 200
    voted = client.post(f"/api/rooms/{code}/vote", json={"value": "8"}, headers=headers)
    assert voted.status_code == 200
    # Control that held before the fix: a guest in the room cannot reveal.
    guest = client.post("/api/rooms/join", json={"code": code, "name": "Gus Guest"}).json()
    reveal = client.post(f"/api/rooms/{code}/reveal", headers=auth_headers(guest["access_token"]))
    assert reveal.status_code == 403
    # A guest token for this room gets the missing room answer on a
    # different room (H6).
    other = client.post("/api/rooms", json={"name": "Other room"}, headers=headers).json()
    cross = client.get(
        f"/api/rooms/{other['room']['code']}",
        headers=auth_headers(guest["access_token"]),
    )
    assert cross.status_code == 404


# ---- PG-S2: HTTP body size limit ----


def test_pg_s2_oversized_login_body_is_refused_with_413(client):
    body = b'{"email": "a@b.com", "password": "' + b"x" * (200 * 1024) + b'"}'
    response = client.post(
        "/api/auth/login", content=body, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"


def test_pg_s2_oversized_chunked_body_is_refused_with_413(client):
    def chunks():
        yield b'{"email": "a@b.com", "password": "'
        for _ in range(20):
            yield b"x" * 8192
        yield b'"}'

    response = client.post(
        "/api/auth/login", content=chunks(), headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 413


def test_pg_s2_normal_bodies_still_work(client, host_and_room):
    host, room = host_and_room
    code = room["room"]["code"]
    login = client.post(
        "/api/auth/login",
        json={"email": "host@example.com", "password": "password123"},
    )
    assert login.status_code == 200
    story = client.post(
        f"/api/rooms/{code}/stories",
        json={"title": "A perfectly normal story title"},
        headers=auth_headers(host["access_token"]),
    )
    assert story.status_code == 201


# ---- SEC5: rate limiter fails degraded, expiry attached at creation ----
# These use hand rolled Redis stand-ins, the same pattern as the wave 2
# S5 tests; the fakeredis runs are the verdict pass reproducers, labelled
# as fakeredis in the wave 5 report (no redis-server exists in this VM).


class _SyncFakeRedis:
    """Sync Redis stand-in tracking values and TTLs like real Redis."""

    def __init__(self):
        self.store = {}
        self.ttls = {}

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return None
        self.store[key] = int(value)
        self.ttls[key] = ex
        return True

    def incr(self, key):
        self.store[key] = self.store.get(key, 0) + 1
        return self.store[key]

    def eval(self, script, numkeys, key, window):
        # Mirror the Lua script: increment, attach expiry on creation.
        count = self.incr(key)
        if count == 1 or self.ttls.get(key) is None:
            self.ttls[key] = window
        return count

    def ttl(self, key):
        if key not in self.store:
            return -2
        return -1 if self.ttls.get(key) is None else self.ttls[key]


def _limiter_with(redis_client):
    import threading

    from app.rate_limit import RateLimiter

    limiter = RateLimiter.__new__(RateLimiter)
    limiter._memory = {}
    limiter._lock = threading.Lock()
    limiter._last_prune = 0.0
    limiter.degraded = False
    limiter._redis = redis_client
    return limiter


def test_sec5_counter_key_always_has_a_ttl(monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
    fake = _SyncFakeRedis()
    limiter = _limiter_with(fake)
    for _ in range(3):
        limiter.check("auth:9.9.9.9", 100)
    # Keys are hashed before storage, so assert on the one stored key.
    (stored_key,) = list(fake.store)
    assert fake.store[stored_key] == 3
    # Never -1: the key was created with its expiry already attached.
    assert fake.ttl(stored_key) > 0


def test_sec5_redis_drop_falls_back_to_memory_limiter(monkeypatch):
    import redis as redis_lib

    from app.config import get_settings
    from app.errors import AppError

    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)

    class DeadRedis:
        def eval(self, *args, **kwargs):
            raise redis_lib.exceptions.ConnectionError("redis went away")

        def incr(self, *args, **kwargs):
            raise redis_lib.exceptions.ConnectionError("redis went away")

    limiter = _limiter_with(DeadRedis())
    # No exception escapes check(): the fallback memory limiter answers.
    for _ in range(3):
        limiter.check("auth:1.2.3.4", 3)
    with pytest.raises(AppError) as excinfo:
        limiter.check("auth:1.2.3.4", 3)
    assert excinfo.value.status_code == 429


# ---- K3: forwarding task death closes the connection ----


def test_k3_forward_send_failure_ends_the_connection(client, host_and_room):
    import asyncio
    import json as json_lib

    from app import ws as ws_mod

    host, room = host_and_room
    code = room["room"]["code"]
    headers = auth_headers(host["access_token"])
    client.post(f"/api/rooms/{code}/stories", json={"title": "S1"}, headers=headers)
    guest = client.post("/api/rooms/join", json={"code": code, "name": "Guest"}).json()

    class StubWS:
        def __init__(self):
            self.inbox = asyncio.Queue()
            self.closed = None
            self.send_text_calls = 0

        async def accept(self):
            pass

        async def close(self, code=1000):
            self.closed = code

        async def send_json(self, data):
            pass

        async def send_text(self, message):
            self.send_text_calls += 1
            raise RuntimeError("send on a broken transport")

        async def receive(self):
            return await self.inbox.get()

    ticket_url = ws_url(client, code, guest["access_token"])
    ticket = ticket_url.split("ticket=", 1)[1]

    async def scenario():
        stub = StubWS()
        task = asyncio.create_task(ws_mod.room_socket(stub, code, ticket))
        # The join broadcast reaches forward_events and its send raises.
        await asyncio.sleep(1.0)
        # Asserted inside the loop, before asyncio.run tears it down, so a
        # done task here means the handler ended on its own, not that the
        # loop closure cancelled it.
        assert task.done(), "handler stayed alive after the forwarding task died"
        assert stub.closed is not None
        assert stub.send_text_calls >= 1
        return stub

    asyncio.run(scenario())
    # No vote from the dead connection was ever applied.
    state = client.get(f"/api/rooms/{code}", headers=headers).json()
    assert state["round"]["vote_count"] == 0
    assert json_lib.dumps(state)  # state stayed readable throughout


# ---- K5: presence parsing skips malformed values ----


class _AsyncFakeRedis:
    """Minimal async Redis stand-in for the presence keys."""

    def __init__(self):
        self.store = {}

    async def set(self, key, value, ex=None):
        self.store[key] = value

    async def get(self, key):
        return self.store.get(key)

    async def mget(self, keys):
        return [self.store.get(key) for key in keys]

    async def delete(self, key):
        self.store.pop(key, None)

    async def scan_iter(self, match=None):
        import fnmatch

        for key in list(self.store):
            if match is None or fnmatch.fnmatch(key, match):
                yield key


def test_k5_get_presence_skips_malformed_values():
    import asyncio

    from app.events import RedisBus

    async def run():
        bus = RedisBus.__new__(RedisBus)
        bus._redis = _AsyncFakeRedis()
        await bus.set_presence("ROOMK5", "user:1", "Alice", True)
        bus._redis.store["presence:ROOMK5:foreign:1"] = "this is not json"
        bus._redis.store["presence:ROOMK5:foreign:2"] = '{"unexpected": "shape"}'
        bus._redis.store["presence:ROOMK5:foreign:3"] = '["not", "an", "object"]'
        people = await bus.get_presence("ROOMK5")
        assert [person["name"] for person in people] == ["Alice"]
        assert people[0]["is_host"] is True

    asyncio.run(run())
