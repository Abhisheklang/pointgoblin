"""Event bus, presence store and websocket ticket store.

Room events are published to a channel per room. With Redis configured the
messages travel through Redis pub and sub, so a vote handled by one API
process reaches clients connected to another process. Without Redis the bus
falls back to process memory, which is handy for tests and local trials.
The fallback is visible: the bus carries a degraded flag that the health
endpoint reports, instead of silently splitting rooms across processes
(M5).
"""

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
from typing import Any
from urllib.parse import urlparse

from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


def redact_url(url: str) -> str:
    """Host and port only, never credentials (M11)."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname or "unknown"
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{host}{port}"
    except Exception:
        return "unparseable-url"


def display_id(key: str, room_code: str = "") -> str:
    """Opaque per-participant display id, scoped to one room (L2).

    HMAC with the server secret over the room code and internal key, so
    the same person gets a different id in every room and ids cannot be
    correlated or brute forced from a leaked participant list. The
    internal key itself never reaches clients.
    """
    message = f"{room_code.upper()}:{key}".encode()
    return hmac.new(get_settings().jwt_secret.encode(), message, hashlib.sha256).hexdigest()[:32]


def _valid_presence(name: Any, is_host: Any) -> bool:
    return isinstance(name, str) and 0 < len(name.strip()) <= 80 and isinstance(is_host, bool)


class Subscription:
    """A bounded queue that receives messages for one room channel.

    The bound is the slow-consumer policy: a client that stops reading can
    hold at most subscription_queue_maxsize (default 50) room-state
    messages. On overflow the oldest queued message is dropped, because
    every message is a full state snapshot and only the latest matters.
    This class backs both the in-memory bus and the Redis bus fan-out, so
    the bound applies to both.
    """

    def __init__(self, channel: str) -> None:
        self.channel = channel
        self.queue: asyncio.Queue[str] = asyncio.Queue(
            maxsize=max(1, get_settings().subscription_queue_maxsize)
        )
        self.loop = asyncio.get_running_loop()
        self.dropped = 0

    def _put_bounded(self, message: str) -> None:
        try:
            self.queue.put_nowait(message)
            return
        except asyncio.QueueFull:
            pass
        self.dropped += 1
        if self.dropped == 1 or self.dropped % 100 == 0:
            logger.warning(
                "Dropped %d queued messages for a slow subscriber on %s",
                self.dropped,
                self.channel,
            )
        try:
            self.queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            self.queue.put_nowait(message)
        except asyncio.QueueFull:
            pass

    def deliver(self, message: str) -> None:
        if self.loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self._put_bounded(message)
        else:
            self.loop.call_soon_threadsafe(self._put_bounded, message)


class EventBus:
    """Interface shared by the Redis and in memory implementations."""

    degraded: bool = False
    backend: str = "memory"

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        raise NotImplementedError

    async def subscribe(self, channel: str) -> Subscription:
        raise NotImplementedError

    async def unsubscribe(self, subscription: Subscription) -> None:
        raise NotImplementedError

    async def set_presence(self, room_code: str, key: str, name: str, is_host: bool) -> None:
        raise NotImplementedError

    async def try_set_presence(
        self, room_code: str, key: str, name: str, is_host: bool, cap: int
    ) -> bool:
        """Set presence only if the room is under its participant cap.

        Returns False when a new participant would exceed the cap. An
        already present participant always succeeds, so duplicate sockets
        and reconnects are not refused by their own seat.
        """
        raise NotImplementedError

    async def remove_presence(self, room_code: str, key: str) -> None:
        raise NotImplementedError

    async def get_presence(self, room_code: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def issue_ticket(self, payload: dict[str, Any], ttl_seconds: int) -> str:
        raise NotImplementedError

    async def consume_ticket(self, ticket: str) -> dict[str, Any] | None:
        raise NotImplementedError

    async def next_state_version(self, room_code: str) -> int:
        raise NotImplementedError

    async def healthy(self) -> bool:
        return not self.degraded


class MemoryBus(EventBus):
    backend = "memory"
    MAX_TICKETS = 10000

    def __init__(self, degraded: bool = False) -> None:
        self.degraded = degraded
        self._subs: dict[str, set[Subscription]] = {}
        self._presence: dict[str, dict[str, dict[str, Any]]] = {}
        self._tickets: dict[str, tuple[float, dict[str, Any]]] = {}
        self._versions: dict[str, int] = {}

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        message = json.dumps(payload)
        for sub in list(self._subs.get(channel, set())):
            sub.deliver(message)

    async def subscribe(self, channel: str) -> Subscription:
        sub = Subscription(channel)
        self._subs.setdefault(channel, set()).add(sub)
        return sub

    async def unsubscribe(self, subscription: Subscription) -> None:
        members = self._subs.get(subscription.channel, set())
        members.discard(subscription)
        if not members:
            self._subs.pop(subscription.channel, None)

    def _prune_presence(self, room_code: str) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        room = self._presence.get(room_code, {})
        for key in [k for k, item in room.items() if item["expires_at"] <= now]:
            room.pop(key, None)
        if not room:
            self._presence.pop(room_code, None)
        return room

    async def set_presence(self, room_code: str, key: str, name: str, is_host: bool) -> None:
        # Same expiry semantics as the Redis bus: each participant's entry
        # carries its own deadline, refreshed only by that participant.
        self._presence.setdefault(room_code, {})[key] = {
            "name": name,
            "is_host": is_host,
            "expires_at": time.monotonic() + get_settings().presence_ttl_seconds,
        }

    async def try_set_presence(
        self, room_code: str, key: str, name: str, is_host: bool, cap: int
    ) -> bool:
        room = self._prune_presence(room_code)
        if key not in room and len(room) >= cap:
            return False
        await self.set_presence(room_code, key, name, is_host)
        return True

    async def remove_presence(self, room_code: str, key: str) -> None:
        room = self._presence.get(room_code, {})
        room.pop(key, None)
        if not room:
            self._presence.pop(room_code, None)

    async def get_presence(self, room_code: str) -> list[dict[str, Any]]:
        room = self._prune_presence(room_code)
        return [
            {"id": display_id(key, room_code), "name": item["name"], "is_host": item["is_host"]}
            for key, item in room.items()
            if _valid_presence(item.get("name"), item.get("is_host"))
        ]

    def _prune_tickets(self) -> None:
        now = time.time()
        for ticket in [t for t, (expires, _) in self._tickets.items() if expires <= now]:
            self._tickets.pop(ticket, None)

    async def issue_ticket(self, payload: dict[str, Any], ttl_seconds: int) -> str:
        self._prune_tickets()
        if len(self._tickets) >= self.MAX_TICKETS:
            # Refuse rather than grow without bound; the caller turns this
            # into a retryable error.
            raise RuntimeError("Too many outstanding websocket tickets")
        ticket = secrets.token_urlsafe(32)
        self._tickets[ticket] = (time.time() + ttl_seconds, dict(payload))
        return ticket

    async def consume_ticket(self, ticket: str) -> dict[str, Any] | None:
        # Pop first: single use even if the payload turns out unusable.
        entry = self._tickets.pop(ticket, None)
        if entry is None:
            return None
        expires, payload = entry
        if expires <= time.time():
            return None
        return payload

    async def next_state_version(self, room_code: str) -> int:
        version = self._versions.get(room_code, 0) + 1
        # Bound the map: versions only need to beat snapshots a client may
        # still hold, so a large counter can restart from the clock.
        if len(self._versions) > 10000:
            self._versions.clear()
        self._versions[room_code] = version
        return version


# Atomic presence cap for Redis (M6): refresh own seat always, take a new
# seat only under the cap, all in one script so concurrent joins cannot
# overshoot between a count check and a set.
_PRESENCE_CAP_SCRIPT = """
local key = KEYS[1]
local pattern = ARGV[3]
if redis.call('EXISTS', key) == 1 then
  redis.call('SET', key, ARGV[1], 'EX', ARGV[2])
  return 1
end
local existing = redis.call('KEYS', pattern)
if #existing >= tonumber(ARGV[4]) then
  return 0
end
redis.call('SET', key, ARGV[1], 'EX', ARGV[2])
return 1
"""


class RedisBus(EventBus):
    """Redis pub and sub with one shared subscription connection per process.

    Every room channel is multiplexed over a single pubsub connection and
    fanned out to local subscribers. Opening one connection per client does
    not scale, so this class never does that.
    """

    backend = "redis"

    def __init__(self, redis_url: str) -> None:
        import redis.asyncio as aioredis

        timeout = get_settings().redis_timeout_seconds
        self.degraded = False
        self._redis = aioredis.from_url(
            redis_url,
            decode_responses=True,
            max_connections=100,
            socket_timeout=timeout,
            socket_connect_timeout=timeout,
            health_check_interval=30,
        )
        self._pubsub = self._redis.pubsub()
        self._local: dict[str, set[Subscription]] = {}
        self._pump_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    async def healthy(self) -> bool:
        try:
            await asyncio.wait_for(self._redis.ping(), timeout=get_settings().redis_timeout_seconds)
            self.degraded = False
            return True
        except Exception:
            self.degraded = True
            return False

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        await self._redis.publish(channel, json.dumps(payload))

    async def _ensure_pump(self) -> None:
        if self._pump_task is not None and not self._pump_task.done():
            return

        async def pump() -> None:
            while True:
                try:
                    channels = [c for c, members in self._local.items() if members]
                    if not channels:
                        await asyncio.sleep(0.2)
                        continue
                    await self._pubsub.subscribe(*channels)
                    async for message in self._pubsub.listen():
                        if message.get("type") != "message":
                            continue
                        channel = str(message["channel"])
                        for sub in list(self._local.get(channel, set())):
                            sub.deliver(str(message["data"]))
                except asyncio.CancelledError:
                    return
                except Exception:
                    self.degraded = True
                    logger.exception("Event bus pump failed. Reconnecting.")
                    await asyncio.sleep(0.5)

        self._pump_task = asyncio.create_task(pump())

    async def subscribe(self, channel: str) -> Subscription:
        sub = Subscription(channel)
        async with self._lock:
            first = channel not in self._local or not self._local[channel]
            self._local.setdefault(channel, set()).add(sub)
            await self._ensure_pump()
            if first:
                await self._pubsub.subscribe(channel)
        return sub

    async def unsubscribe(self, subscription: Subscription) -> None:
        async with self._lock:
            members = self._local.get(subscription.channel, set())
            members.discard(subscription)
            if not members:
                self._local.pop(subscription.channel, None)
                try:
                    await self._pubsub.unsubscribe(subscription.channel)
                except Exception:
                    logger.warning("Pubsub unsubscribe failed", exc_info=True)

    @staticmethod
    def _presence_key(room_code: str, key: str) -> str:
        return f"presence:{room_code}:{key}"

    async def set_presence(self, room_code: str, key: str, name: str, is_host: bool) -> None:
        # One Redis key per participant, each with its own short TTL
        # (presence_ttl_seconds, default 300 seconds). Only this
        # participant's own join or activity refreshes this key, so a
        # crashed session's ghost expires within the TTL and a new join in
        # the room can never resurrect or extend a stale participant.
        value = json.dumps({"name": name, "is_host": is_host})
        await self._redis.set(
            self._presence_key(room_code, key),
            value,
            ex=max(1, get_settings().presence_ttl_seconds),
        )

    async def try_set_presence(
        self, room_code: str, key: str, name: str, is_host: bool, cap: int
    ) -> bool:
        value = json.dumps({"name": name, "is_host": is_host})
        result = await self._redis.eval(
            _PRESENCE_CAP_SCRIPT,
            1,
            self._presence_key(room_code, key),
            value,
            max(1, get_settings().presence_ttl_seconds),
            f"presence:{room_code}:*",
            cap,
        )
        return int(result) == 1

    async def remove_presence(self, room_code: str, key: str) -> None:
        await self._redis.delete(self._presence_key(room_code, key))

    async def get_presence(self, room_code: str) -> list[dict[str, Any]]:
        prefix = f"presence:{room_code}:"
        keys = [key async for key in self._redis.scan_iter(match=f"{prefix}*")]
        if not keys:
            return []
        # One MGET for the whole room instead of a GET per participant (M6).
        values = await self._redis.mget(keys)
        people = []
        for redis_key, value in zip(keys, values, strict=False):
            if value is None:
                continue
            # Parse defensively per entry (K5): one malformed or foreign
            # value under the presence prefix must not break state
            # assembly for the whole room. Skip it and log, so the bad
            # entry degrades to a missing participant. Types are checked
            # too: a foreign value must not put a dict where the client
            # expects a name (M6).
            try:
                item = json.loads(value)
                name = item["name"]
                is_host = item["is_host"]
            except (json.JSONDecodeError, KeyError, TypeError):
                logger.warning("Skipping a malformed presence value")
                continue
            if not _valid_presence(name, is_host):
                logger.warning("Skipping a presence value with invalid types")
                continue
            key = redis_key[len(prefix) :]
            people.append({"id": display_id(key, room_code), "name": name, "is_host": is_host})
        return people

    @staticmethod
    def _ticket_key(ticket: str) -> str:
        # Store only a hash of the ticket, so a Redis dump does not hand
        # out live tickets.
        return "wsticket:" + hashlib.sha256(ticket.encode()).hexdigest()

    async def issue_ticket(self, payload: dict[str, Any], ttl_seconds: int) -> str:
        ticket = secrets.token_urlsafe(32)
        await self._redis.set(
            self._ticket_key(ticket), json.dumps(payload), ex=ttl_seconds, nx=True
        )
        return ticket

    async def consume_ticket(self, ticket: str) -> dict[str, Any] | None:
        # GETDEL is atomic: exactly one connection can spend a ticket.
        value = await self._redis.getdel(self._ticket_key(ticket))
        if value is None:
            return None
        try:
            payload = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return None
        return payload if isinstance(payload, dict) else None

    async def next_state_version(self, room_code: str) -> int:
        version = int(await self._redis.incr(f"stateversion:{room_code}"))
        # Let idle room counters expire with the room itself.
        await self._redis.expire(f"stateversion:{room_code}", 7 * 24 * 3600)
        return version


def create_bus() -> EventBus:
    if settings.event_bus == "redis":
        try:
            import redis as redis_lib

            client = redis_lib.Redis.from_url(
                settings.redis_url,
                socket_timeout=settings.redis_timeout_seconds,
                socket_connect_timeout=settings.redis_timeout_seconds,
            )
            client.ping()
            client.close()
            logger.info("Event bus: Redis at %s", redact_url(settings.redis_url))
            return RedisBus(settings.redis_url)
        except Exception as exc:
            # Visible degradation (M5): health reports degraded and the
            # log names the target without its credentials (M11). Rooms
            # still work on one process instead of failing to start.
            logger.error(
                "Redis at %s is not reachable (%s). Falling back to the in "
                "memory event bus. Multi process deployments will split "
                "rooms until Redis is back.",
                redact_url(settings.redis_url),
                type(exc).__name__,
            )
            return MemoryBus(degraded=True)
    logger.info("Event bus: in memory")
    return MemoryBus()


bus: EventBus = create_bus()
