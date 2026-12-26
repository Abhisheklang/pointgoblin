"""WebSocket endpoint that streams live room state to participants.

Connections authenticate with a short lived, single use ticket issued by
POST /api/auth/ws-ticket, passed as ?ticket=. The long lived session
token never appears in a socket URL, so it cannot leak through access
logs (H7). There is deliberately no token query parameter fallback.
"""

import asyncio
import json
import logging
import time
from collections.abc import Callable
from typing import Any

import jwt
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from app import repositories, schemas, services
from app.config import get_settings
from app.database import SessionLocal
from app.errors import AppError
from app.events import bus, display_id
from app.rate_limit import limiter
from app.security import validate_claims

logger = logging.getLogger(__name__)
router = APIRouter(tags=["websocket"])

BROADCAST_COALESCE_SECONDS = 0.075
_pending_broadcasts: dict[str, asyncio.Task[None]] = {}
_dirty_broadcasts: set[str] = set()
_broadcast_retries: dict[str, int] = {}
# Live connections per (room, participant) on this process. The same
# participant can hold two sockets at once (a second tab, or a reconnect
# overlapping the old socket), and closing one must not remove the
# presence entry the other still owns. The count also caps duplicate
# sockets per participant (H3).
_presence_refs: dict[tuple[str, str], int] = {}

ACK_ACTIONS = {"vote", "reveal", "reset", "add_story", "activate_story", "retract_vote"}


class MessageRateLimiter:
    """Fixed window counter for one websocket connection.

    Mirrors the window style of app.rate_limit.RateLimiter, but scoped to a
    single connection so it needs no shared store.
    """

    def __init__(self, limit: int, window_seconds: int) -> None:
        self._limit = limit
        self._window = window_seconds
        self._hits: list[float] = []

    def allow(self) -> bool:
        now = time.monotonic()
        self._hits = [t for t in self._hits if now - t < self._window]
        if len(self._hits) >= self._limit:
            return False
        self._hits.append(now)
        return True


def _actor_from_ticket(payload: dict[str, Any] | None, code: str) -> dict[str, Any] | None:
    if not payload or payload.get("room_code") != code.upper():
        return None
    actor = {key: payload.get(key) for key in ("sub", "name", "scope", "room", "jti", "iat", "exp")}
    try:
        validate_claims(actor)
    except jwt.PyJWTError:
        return None
    if float(actor["exp"]) <= time.time():
        return None
    if actor["scope"] == "guest" and actor["room"] != code.upper():
        return None
    return actor


def _check_connect(code: str, actor: dict[str, Any]) -> dict[str, Any]:
    """Database checks for a new socket. Runs in a thread.

    The session is created and closed in this thread: a session used in
    a worker thread and closed from the event loop can race its own
    connection return. Raises AppError with the status the caller maps
    to a close code: 404 for a missing, expired or not joined room (one
    answer for all, H6), 401 for a revoked or deleted identity, 403 for
    a full room.
    """
    db = SessionLocal()
    try:
        return _check_connect_db(db, code, actor)
    finally:
        db.close()


def _check_connect_db(db: Any, code: str, actor: dict[str, Any]) -> dict[str, Any]:
    room = services.require_room(db, code)
    if repositories.is_token_revoked(db, actor):
        raise AppError(401, "unauthorized", "That sign in token is not valid")
    if actor["scope"] == "user":
        if repositories.get_user_by_id(db, str(actor["sub"])) is None:
            raise AppError(401, "unauthorized", "That sign in token is not valid")
        if not services.is_room_member(db, room, actor):
            raise AppError(404, "not_found", "That room code does not exist")
    # Seat the identity if it has no seat yet (legacy tokens), under the
    # same participant cap as join and vote (H2).
    services.seat_participant(
        db, room, services.participant_key(actor), str(actor["name"]), str(actor["scope"])
    )
    data = services.collect_room_data(db, room)
    you = services._you_for(data, room, actor)
    return {
        "room_code": room.code,
        "is_host": you["is_host"],
        "my_vote": you["my_vote"],
        "story_id": you["story_id"],
    }


@router.websocket("/ws/rooms/{code}")
async def room_socket(websocket: WebSocket, code: str, ticket: str = "") -> None:
    # Accept before any close: a close sent before accept is delivered to
    # the browser as a plain HTTP rejection (code 1006), so the specific
    # 44xx codes below would never reach the client and it would sit in
    # its reconnect loop instead of showing the fatal-error message.
    await websocket.accept()
    ws_settings = get_settings()
    client = getattr(websocket, "client", None)
    client_host = client.host if client else "unknown"
    try:
        await limiter.check_async(f"ws-connect:{client_host}", ws_settings.ws_connection_rate_limit)
        await limiter.check_async(
            f"ws-connect-room:{client_host}:{code.upper()}",
            ws_settings.ws_connection_rate_limit,
        )
    except AppError:
        await websocket.close(code=4429)
        return
    try:
        payload = await bus.consume_ticket(ticket) if ticket else None
    except Exception as exc:
        logger.warning("Websocket ticket check failed (%s)", type(exc).__name__)
        await websocket.close(code=1011)
        return
    actor = _actor_from_ticket(payload, code)
    if actor is None:
        await websocket.close(code=4401)
        return

    try:
        info = await asyncio.to_thread(_check_connect, code, actor)
    except AppError as exc:
        close_code = {401: 4401, 403: 4413}.get(exc.status_code, 4404)
        await websocket.close(code=close_code)
        return
    except Exception:
        logger.exception("Websocket setup failed")
        await websocket.close(code=1011)
        return

    room_code = info["room_code"]
    is_host = info["is_host"]
    key = services.participant_key(actor)
    ref = (room_code, key)
    # Reserve the duplicate socket slot with no await between check and
    # increment, so concurrent sockets for one participant cannot all
    # pass the cap (H3).
    if _presence_refs.get(ref, 0) >= ws_settings.ws_max_sockets_per_participant:
        await websocket.close(code=4429)
        return
    _presence_refs[ref] = _presence_refs.get(ref, 0) + 1

    subscription = None
    tasks: list[asyncio.Task[None]] = []
    presence_set = False
    try:
        try:
            seated = await bus.try_set_presence(
                room_code,
                key,
                str(actor["name"]),
                is_host,
                ws_settings.max_participants_per_room,
            )
        except Exception as exc:
            # Presence storage down must not refuse the socket outright;
            # the participant seat in the database still bounds voting.
            logger.warning("Presence write failed (%s)", type(exc).__name__)
            seated = True
        if not seated:
            await websocket.close(code=4413)
            return
        presence_set = True
        try:
            subscription = await bus.subscribe(f"room:{room_code}")
        except Exception:
            logger.exception("Websocket subscribe failed")
            await websocket.close(code=1011)
            return

        # One outbound queue and one sender task (M15): state frames,
        # acks, pongs and error frames can never interleave on the wire.
        outbound: asyncio.Queue[str] = asyncio.Queue(maxsize=100)

        def enqueue(message: str) -> None:
            try:
                outbound.put_nowait(message)
                return
            except asyncio.QueueFull:
                pass
            try:
                outbound.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                outbound.put_nowait(message)
            except asyncio.QueueFull:
                pass

        def send_frame(frame: dict[str, Any]) -> None:
            enqueue(json.dumps(frame))

        async def sender() -> None:
            while True:
                message = await outbound.get()
                try:
                    await asyncio.wait_for(
                        websocket.send_text(message),
                        timeout=ws_settings.ws_send_timeout_seconds,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Broken transport or a client that stopped reading:
                    # close instead of buffering state for it forever.
                    logger.warning("Closing a websocket whose send failed")
                    try:
                        await asyncio.wait_for(
                            websocket.close(),
                            timeout=min(2.0, ws_settings.ws_send_timeout_seconds),
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
                    return

        async def forward_events() -> None:
            while True:
                message = await subscription.queue.get()
                enqueue(message)

        async def refresh_presence() -> None:
            # Presence entries expire at presence_ttl_seconds so a crashed
            # session does not linger as a ghost. A live connection
            # refreshes its own entry well before that deadline. Failures
            # are logged and retried, never silent task death (M15), and
            # a revoked identity (kick, logout, password change) is
            # disconnected here as well as refused on its next action.
            interval = max(0.5, ws_settings.presence_ttl_seconds / 3)
            while True:
                await asyncio.sleep(interval)

                def _revoked() -> bool:
                    check_db = SessionLocal()
                    try:
                        return repositories.is_token_revoked(check_db, actor)
                    finally:
                        check_db.close()

                try:
                    if await asyncio.to_thread(_revoked):
                        logger.info("Closing a websocket for a revoked session")
                        await websocket.close(code=4401)
                        return
                    await bus.set_presence(room_code, key, str(actor["name"]), is_host)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Presence refresh failed (%s)", type(exc).__name__)

        async def expire_at_token_end() -> None:
            # An open socket must not outlive its token (M1).
            delay = float(actor["exp"]) - time.time()
            if delay > 0:
                await asyncio.sleep(delay)
            logger.info("Closing a websocket at token expiry")
            try:
                await websocket.close(code=4401)
            except Exception:
                pass

        sender_task = asyncio.create_task(sender())
        forward_task = asyncio.create_task(forward_events())
        presence_task = asyncio.create_task(refresh_presence())
        expiry_task = asyncio.create_task(expire_at_token_end())
        tasks = [sender_task, forward_task, presence_task, expiry_task]

        send_frame(
            {
                "type": "you",
                "id": display_id(key, room_code),
                "name": str(actor["name"]),
                "is_host": is_host,
                "my_vote": info["my_vote"],
                "story_id": info["story_id"],
            }
        )
        await broadcast_fresh_state(room_code)

        message_limiter = MessageRateLimiter(
            ws_settings.ws_message_rate_limit, ws_settings.rate_window_seconds
        )
        over_limit_strikes = 0
        try:
            while True:
                receive_task = asyncio.ensure_future(websocket.receive())
                watched = {receive_task, sender_task, forward_task}
                done, _pending = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
                if receive_task not in done:
                    receive_task.cancel()
                    await asyncio.gather(receive_task, return_exceptions=True)
                    logger.warning("Closing a websocket whose send path ended")
                    break
                message = receive_task.result()
                if message["type"] == "websocket.disconnect":
                    raise WebSocketDisconnect(message.get("code", 1000))
                if message["type"] != "websocket.receive":
                    continue
                # Every frame counts against the limiter first, binary
                # and oversized included, and no presence write happens
                # per frame (H3). Presence is the heartbeat task's job.
                if not message_limiter.allow():
                    over_limit_strikes += 1
                    if over_limit_strikes >= 20:
                        logger.warning("Closing a websocket flooding past the rate limit")
                        await websocket.close(code=4429)
                        break
                    continue
                if "text" not in message or message["text"] is None:
                    # Binary frames carry no action. Counted above, then
                    # ignored; the connection survives (PG-A2).
                    continue
                raw = message["text"]
                if len(raw.encode("utf-8")) > ws_settings.ws_max_message_bytes:
                    logger.warning("Dropped an oversized websocket message")
                    send_frame(
                        {
                            "type": "error",
                            "code": "bad_message",
                            "message": "That message was too large",
                        }
                    )
                    continue
                try:
                    await handle_message(room_code, actor, raw, send_frame)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Failed to handle a websocket message")
        except WebSocketDisconnect:
            pass
    finally:
        # Cleanup is shielded: a transport that cancels the handler the
        # moment the client disconnects must not strand the presence
        # entry, the subscription or the leave broadcast. The wait is
        # bounded so shutdown cannot hang on it either.
        async def _cleanup() -> None:
            for task in tasks:
                task.cancel()
            if tasks:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*tasks, return_exceptions=True), timeout=5
                    )
                except TimeoutError:
                    logger.warning("Websocket cleanup tasks did not stop in time")
            if subscription is not None:
                try:
                    await bus.unsubscribe(subscription)
                except Exception:
                    logger.warning("Websocket unsubscribe failed", exc_info=True)
            remaining = _presence_refs.get(ref, 1) - 1
            if remaining > 0:
                _presence_refs[ref] = remaining
            else:
                _presence_refs.pop(ref, None)
                if presence_set:
                    try:
                        await bus.remove_presence(room_code, key)
                    except Exception:
                        logger.warning("Presence removal failed", exc_info=True)
                    # Publish inline, not via the coalescing task: this
                    # handler is ending, and a task scheduled on its loop
                    # may never run, leaving remaining clients with a
                    # stale participant list.
                    try:
                        await _publish_fresh_state(room_code)
                    except Exception:
                        logger.warning("Leave broadcast failed", exc_info=True)

        cleanup_task = asyncio.ensure_future(_cleanup())
        deadline = time.monotonic() + 10
        while not cleanup_task.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(cleanup_task),
                    timeout=max(0.1, deadline - time.monotonic()),
                )
            except asyncio.CancelledError:
                if time.monotonic() >= deadline:
                    break
                continue
            except TimeoutError:
                logger.warning("Websocket cleanup did not finish in time")
                break


def collect_state_data(room_code: str) -> dict[str, Any] | None:
    """Collect the database part of the room state. Runs in a thread."""
    db = SessionLocal()
    try:
        room = services.require_room(db, room_code)
        return services.collect_room_data(db, room)
    except AppError:
        return None
    finally:
        db.close()


async def _publish_fresh_state(room_code: str) -> None:
    data = await asyncio.to_thread(collect_state_data, room_code)
    if data is None:
        return
    try:
        people = await bus.get_presence(room_code)
    except Exception as exc:
        logger.warning("Presence read failed (%s)", type(exc).__name__)
        people = []
    try:
        version = await bus.next_state_version(room_code)
    except Exception:
        version = int(time.time() * 1000)
    await bus.publish(
        f"room:{room_code}",
        services.assemble_state(
            data,
            people,
            version=version,
            degraded=bool(getattr(bus, "degraded", False)),
        ),
    )


async def broadcast_fresh_state(room_code: str) -> None:
    """Broadcast the current room state, coalescing bursts into one send.

    Joins, leaves and votes often arrive in a burst. Sending the full state
    for every single trigger floods every client, so triggers inside a short
    window collapse into one broadcast of the latest state. A failed
    broadcast is logged and retried once instead of killing the task and
    leaving clients with no state and no error (H5).
    """
    if room_code in _pending_broadcasts:
        _dirty_broadcasts.add(room_code)
        return

    async def send_latest() -> None:
        try:
            await asyncio.sleep(BROADCAST_COALESCE_SECONDS)
            await _publish_fresh_state(room_code)
            _broadcast_retries.pop(room_code, None)
        except Exception as exc:
            logger.warning("Broadcast to room %s failed (%s)", room_code, type(exc).__name__)
            retries = _broadcast_retries.get(room_code, 0)
            if retries < 1:
                _broadcast_retries[room_code] = retries + 1
                _dirty_broadcasts.add(room_code)
        finally:
            _pending_broadcasts.pop(room_code, None)
            if room_code in _dirty_broadcasts:
                _dirty_broadcasts.discard(room_code)
                await broadcast_fresh_state(room_code)

    _pending_broadcasts[room_code] = asyncio.create_task(send_latest())


def apply_action(room_code: str, actor: dict[str, Any], data: dict[str, Any]) -> str | None:
    """Apply one client action in a worker thread.

    Returns None on success, or the refusal message on failure, so the
    caller can send the client an error frame instead of failing in
    silence (V3).
    """
    db = SessionLocal()
    try:
        if repositories.is_token_revoked(db, actor):
            return "Your session is no longer valid. Please rejoin the room."
        if actor.get("scope") == "user" and (
            repositories.get_user_by_id(db, str(actor.get("sub", ""))) is None
        ):
            return "Your session is no longer valid. Please rejoin the room."
        room = services.require_room(db, room_code)
        action = data.get("action")
        if action == "vote":
            services.cast_vote(db, room, actor, str(data.get("value", "")))
        elif action == "retract_vote":
            services.retract_vote(db, room, actor)
        elif action == "reveal":
            services.reveal_votes(db, room, actor)
        elif action == "reset":
            services.reset_round(db, room, actor)
        elif action == "add_story":
            # Same schema validation as the REST route (V2): blank titles
            # are rejected and over-long titles are refused, never silently
            # truncated.
            try:
                payload = schemas.CreateStoryRequest(title=str(data.get("title", "")))
            except ValidationError:
                return "Story title must be between 1 and 200 characters"
            services.add_story(db, room, actor, payload.title)
        elif action == "activate_story":
            services.activate_story(db, room, actor, str(data.get("story_id", "")))
        else:
            return "Unknown action"
        return None
    except AppError as exc:
        logger.info("Action refused: %s", exc.message)
        return exc.message
    finally:
        db.close()


async def handle_message(
    room_code: str,
    actor: dict[str, Any],
    raw: str,
    send_frame: Callable[[dict[str, Any]], None],
) -> None:
    """Apply one client action, ack it, then broadcast the fresh state.

    Refused actions get an error frame back to the sender (V3), so a
    refused vote, reveal or activation is never invisible to the client.
    Successful actions get an ack naming the action, and ping gets a
    pong, so the client can tell a live socket from a half open one.
    """
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        send_frame(
            {"type": "error", "code": "bad_message", "message": "That message was not valid JSON"}
        )
        return
    if not isinstance(data, dict):
        send_frame(
            {"type": "error", "code": "bad_message", "message": "That message was not an action"}
        )
        return
    action = data.get("action")
    if action == "ping":
        send_frame({"type": "pong"})
        return
    if action not in ACK_ACTIONS:
        send_frame({"type": "error", "code": "unknown_action", "message": "Unknown action"})
        return
    refusal = await asyncio.to_thread(apply_action, room_code, actor, data)
    if refusal is None:
        ack: dict[str, Any] = {"type": "ack", "action": action}
        if action == "vote":
            ack["my_vote"] = str(data.get("value", ""))
        send_frame(ack)
        await broadcast_fresh_state(room_code)
    else:
        send_frame({"type": "error", "code": "action_refused", "message": refusal})
