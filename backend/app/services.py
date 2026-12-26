"""Room and voting business logic, plus room state assembly."""

import asyncio
import logging
import statistics
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import repositories
from app.config import get_settings
from app.errors import AppError, bad_request, forbidden, not_found
from app.events import bus, display_id
from app.models import Room, Story, User

logger = logging.getLogger(__name__)

DECK = ["0", "1", "2", "3", "5", "8", "13", "21", "?", "pass"]
NUMERIC = {value for value in DECK if value.isdigit()}

# Per room process locks (H4). The database row lock serializes writers
# across processes on Postgres; this lock serializes them inside one
# process, which is the only option on SQLite where SELECT FOR UPDATE is
# a plain read. Every guarded room write takes both, in this order.
_room_locks: dict[str, threading.RLock] = {}
_room_locks_guard = threading.Lock()


@contextmanager
def room_guard(room_id: str) -> Iterator[None]:
    with _room_locks_guard:
        if len(_room_locks) > 10000:
            # Rooms expire, so an unbounded lock map would grow forever.
            # Dropping unlocked entries is safe: a later writer recreates.
            for key in [k for k, lock in _room_locks.items() if not lock.locked()]:
                _room_locks.pop(key, None)
        lock = _room_locks.setdefault(room_id, threading.RLock())
    with lock:
        yield


def numeric_average(values: list[str]) -> float | None:
    numbers = [int(v) for v in values if v in NUMERIC]
    if not numbers:
        return None
    return round(statistics.fmean(numbers), 1)


def agreement_percent(values: list[str]) -> int | None:
    """Share of all votes on the most common numeric card (L1).

    Pass and question votes count in the denominator: one numeric vote
    plus nine passes is not 100 percent agreement.
    """
    numbers = [v for v in values if v in NUMERIC]
    if not numbers:
        return None
    top = max(set(numbers), key=numbers.count)
    return round(100 * numbers.count(top) / len(values))


def numeric_agreement_percent(values: list[str]) -> int | None:
    """Agreement among numeric votes only, kept as a labelled extra."""
    numbers = [v for v in values if v in NUMERIC]
    if not numbers:
        return None
    top = max(set(numbers), key=numbers.count)
    return round(100 * numbers.count(top) / len(numbers))


def room_expired(room: Room) -> bool:
    created = room.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return created + timedelta(days=get_settings().room_expiry_days) < datetime.now(UTC)


def require_room(db: Session, code: str) -> Room:
    room = repositories.get_room_by_code(db, code)
    # An expired room answers exactly like a missing one (H6, M16).
    if room is None or room_expired(room):
        raise not_found("That room code does not exist")
    return room


def require_host(room: Room, actor: dict[str, Any]) -> None:
    if actor.get("scope") != "user" or room.host_id != actor.get("sub"):
        raise forbidden("Only the host can do that")


def participant_key(actor: dict[str, Any]) -> str:
    return str(actor.get("sub", "unknown"))


def is_room_member(db: Session, room: Room, actor: dict[str, Any]) -> bool:
    """Whether a user-scope actor belongs to the room (SEC6).

    The host is always a member. Any other registered account needs a
    membership record, created when it joins the room while signed in.
    Guest actors are bound to their room by their token and never reach
    this check.
    """
    if room.host_id is not None and room.host_id == actor.get("sub"):
        return True
    return repositories.is_room_member(db, room.id, str(actor.get("sub", "")))


def require_room_membership(db: Session, room: Room, actor: dict[str, Any]) -> None:
    """Refuse a user-scope actor that never joined the room (SEC6).

    The refusal is a 404 with the missing room message, so probing cannot
    tell an existing room from a missing one (H6).
    """
    if actor.get("scope") == "user" and not is_room_member(db, room, actor):
        raise not_found("That room code does not exist")


def seat_participant(db: Session, room: Room, key: str, name: str, scope: str) -> None:
    """Record one voting identity in the room, enforcing the cap (H2).

    Runs under the room lock so the count check and the insert cannot be
    raced by concurrent joins. Raises 403 when the room is full.
    """
    settings = get_settings()
    with room_guard(room.id):
        repositories.lock_room(db, room.id)
        repositories.prune_expired_guest_participants(db, room.id, settings.guest_token_minutes)
        existing = repositories.get_participant(db, room.id, key)
        if existing is not None:
            repositories.touch_participant(db, existing, name)
            db.commit()
            return
        if repositories.count_participants(db, room.id) >= settings.max_participants_per_room:
            db.rollback()
            raise AppError(403, "room_full", "This room is full")
        repositories.add_participant(db, room.id, key, name, scope)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            if repositories.get_participant(db, room.id, key) is None:
                raise
            logger.info("Participant seat race resolved for room %s", room.code)
            _ = exc


def collect_room_data(db: Session, room: Room) -> dict[str, Any]:
    """Read everything the room state needs from the database.

    This function is pure blocking database work. Async callers run it in a
    thread so the event loop stays free for socket traffic.
    """
    stories = repositories.list_stories(db, room.id)
    # One active-story selector for the whole app: repositories.get_active_story.
    # The state clients see and the story cast_vote lands votes on both come
    # from this function, so they can never diverge.
    active = repositories.get_active_story(db, room.id)
    votes_data: list[dict[str, str]] = []
    if active is not None:
        votes_data = [
            {
                "id": display_id(v.participant_key, room.code),
                "name": v.participant_name,
                "value": v.value,
            }
            for v in repositories.list_votes(db, active.id)
        ]
    return {
        "room": {
            "code": room.code,
            "name": room.name,
            "host_name": room.host.name if room.host else None,
        },
        "stories": [{"id": s.id, "title": s.title, "status": s.status} for s in stories],
        "active_id": active.id if active is not None else None,
        "active_status": active.status if active is not None else None,
        "votes": votes_data,
    }


def assemble_state(
    data: dict[str, Any],
    people: list[dict[str, Any]],
    version: int = 0,
    degraded: bool = False,
    you: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Combine database data and live presence into the public room state.

    Vote values stay hidden until the round is revealed. The version is a
    per room monotonic counter so clients can ignore an older snapshot
    that arrives after a newer one (M5).
    """
    round_data: dict[str, Any] | None = None
    if data["active_id"] is not None:
        votes = data["votes"]
        revealed = data["active_status"] == "revealed"
        round_data = {
            "story_id": data["active_id"],
            "revealed": revealed,
            # Voted state is keyed by the stable per-participant id, never
            # by display name: two same-name participants are separate
            # identities and must not corrupt each other's UI (U2, U3).
            "voted": [v["id"] for v in votes],
            "vote_count": len(votes),
            "results": None,
        }
        if revealed:
            values = [v["value"] for v in votes]
            round_data["results"] = {
                "votes": sorted(votes, key=lambda item: item["name"].lower()),
                "average": numeric_average(values),
                "agreement": agreement_percent(values),
                "numeric_agreement": numeric_agreement_percent(values),
                "vote_count": len(values),
                "numeric_count": len([v for v in values if v in NUMERIC]),
                "empty": len(values) == 0,
            }
    state: dict[str, Any] = {
        "type": "state",
        "version": version,
        "degraded": degraded,
        "room": data["room"],
        "deck": DECK,
        "participants": people,
        "stories": data["stories"],
        "round": round_data,
    }
    if you is not None:
        state["you"] = you
    return state


def _you_for(data: dict[str, Any], room: Room, actor: dict[str, Any]) -> dict[str, Any]:
    my_id = display_id(participant_key(actor), room.code)
    my_vote = None
    for vote in data["votes"]:
        if vote["id"] == my_id:
            my_vote = vote["value"]
            break
    return {
        "id": my_id,
        "name": str(actor.get("name", "")),
        "is_host": actor.get("scope") == "user" and room.host_id == actor.get("sub"),
        "my_vote": my_vote,
        "story_id": data["active_id"],
    }


async def build_state(
    db: Session, room: Room, actor: dict[str, Any] | None = None
) -> dict[str, Any]:
    # collect_room_data is blocking database work: run it in a thread, the
    # same pattern the websocket path uses, so REST callers never stall the
    # event loop for socket traffic (V1).
    data = await asyncio.to_thread(collect_room_data, db, room)
    degraded = bool(getattr(bus, "degraded", False))
    try:
        people = await bus.get_presence(room.code)
    except Exception as exc:
        # Presence is decoration on committed state, never a reason to
        # fail the request that committed it (H5).
        logger.warning("Presence read failed (%s)", type(exc).__name__)
        people = []
        degraded = True
    try:
        version = await bus.next_state_version(room.code)
    except Exception:
        version = int(time.time() * 1000)
        degraded = True
    you = _you_for(data, room, actor) if actor is not None else None
    return assemble_state(data, people, version=version, degraded=degraded, you=you)


async def broadcast_state(
    db: Session, room: Room, actor: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Publish the room state, returning it to the caller either way.

    A Redis failure after the database commit must not turn a committed
    mutation into a 500 the client retries into a duplicate (H5). The
    shared broadcast never carries the caller's own you block.
    """
    state = await build_state(db, room, actor)
    shared = {key: value for key, value in state.items() if key != "you"}
    try:
        await bus.publish(f"room:{room.code}", shared)
    except Exception as exc:
        logger.warning(
            "Broadcast to room %s failed (%s). The change is saved; clients "
            "will catch up on the next state.",
            room.code,
            type(exc).__name__,
        )
        state["degraded"] = True
    return state


def _guarded_room(db: Session, room: Room) -> Room:
    """Lock the room row and drop stale identity map state (H4)."""
    locked = repositories.lock_room(db, room.id)
    db.expire_all()
    return locked or room


def cast_vote(db: Session, room: Room, actor: dict[str, Any], value: str) -> Story:
    if value not in DECK:
        raise bad_request("Pick a card from the deck")
    settings = get_settings()
    with room_guard(room.id):
        room = _guarded_room(db, room)
        require_room_membership(db, room, actor)
        story = repositories.get_active_story(db, room.id)
        if story is None:
            db.rollback()
            raise bad_request("There is no active story to vote on")
        if story.status == "revealed":
            db.rollback()
            raise bad_request("Votes are already revealed for this story")
        # One seated participant row per voting identity, cap enforced
        # here as well as at join (H2). A legacy token with no seat takes
        # one now, under the same cap, instead of voting uncounted.
        repositories.prune_expired_guest_participants(db, room.id, settings.guest_token_minutes)
        key = participant_key(actor)
        participant = repositories.get_participant(db, room.id, key)
        if participant is None:
            if repositories.count_participants(db, room.id) >= settings.max_participants_per_room:
                db.rollback()
                raise AppError(403, "room_full", "This room is full")
            repositories.add_participant(
                db, room.id, key, str(actor["name"]), str(actor.get("scope", "guest"))
            )
        else:
            repositories.touch_participant(db, participant, str(actor["name"]))
        existing_vote = repositories.find_vote(db, story.id, key)
        if (
            existing_vote is None
            and repositories.count_votes(db, story.id) >= settings.max_participants_per_room
        ):
            db.rollback()
            raise AppError(403, "room_full", "This room is full")
        repositories.upsert_vote(db, story.id, key, str(actor["name"]), value, commit=False)
        db.commit()
        return story


def retract_vote(db: Session, room: Room, actor: dict[str, Any]) -> Story:
    with room_guard(room.id):
        room = _guarded_room(db, room)
        require_room_membership(db, room, actor)
        story = repositories.get_active_story(db, room.id)
        if story is None:
            db.rollback()
            raise bad_request("There is no active story")
        if story.status == "revealed":
            db.rollback()
            raise bad_request("Votes are already revealed for this story")
        vote = repositories.find_vote(db, story.id, participant_key(actor))
        if vote is not None:
            db.delete(vote)
        db.commit()
        return story


def reveal_votes(db: Session, room: Room, actor: dict[str, Any]) -> Story:
    with room_guard(room.id):
        room = _guarded_room(db, room)
        require_host(room, actor)
        story = repositories.get_active_story(db, room.id)
        if story is None:
            db.rollback()
            raise bad_request("There is no active story to reveal")
        story.status = "revealed"
        db.commit()
        return story


def reset_round(db: Session, room: Room, actor: dict[str, Any]) -> Story:
    with room_guard(room.id):
        room = _guarded_room(db, room)
        require_host(room, actor)
        story = repositories.get_active_story(db, room.id)
        if story is None:
            db.rollback()
            raise bad_request("There is no active story to reset")
        repositories.delete_votes_for_story(db, story.id, commit=False)
        story.status = "active"
        db.commit()
        return story


def _activate_locked(db: Session, room: Room, target: Story) -> Story:
    """Make target the only active story. Caller holds the room guard."""
    if target.status in ("revealed", "done"):
        # A revote round starts clean (M7): votes cast before the reveal
        # must not reappear as the new round.
        repositories.delete_votes_for_story(db, target.id, commit=False)
    db.query(Story).filter(
        Story.room_id == room.id,
        Story.id != target.id,
        Story.status.in_(["active", "revealed"]),
    ).update({"status": "done"}, synchronize_session="fetch")
    target.status = "active"
    db.commit()
    return target


def add_story(db: Session, room: Room, actor: dict[str, Any], title: str) -> Story:
    with room_guard(room.id):
        room = _guarded_room(db, room)
        require_host(room, actor)
        # Cap the queue (K4) inside the lock, so concurrent adds cannot
        # overshoot it or race the first story activation (M7).
        if repositories.count_stories(db, room.id) >= get_settings().max_stories_per_room:
            db.rollback()
            raise bad_request("This room has reached its story limit")
        story = repositories.create_story(db, room.id, title, commit=False)
        if repositories.get_active_story(db, room.id) is None:
            return _activate_locked(db, room, story)
        db.commit()
        return story


def activate_story(db: Session, room: Room, actor: dict[str, Any], story_id: str) -> Story:
    with room_guard(room.id):
        room = _guarded_room(db, room)
        require_host(room, actor)
        target = repositories.get_story(db, story_id)
        if target is None or target.room_id != room.id:
            db.rollback()
            raise not_found("That story does not exist in this room")
        return _activate_locked(db, room, target)


def update_story(
    db: Session, room: Room, actor: dict[str, Any], story_id: str, title: str
) -> Story:
    with room_guard(room.id):
        room = _guarded_room(db, room)
        require_host(room, actor)
        target = repositories.get_story(db, story_id)
        if target is None or target.room_id != room.id:
            db.rollback()
            raise not_found("That story does not exist in this room")
        target.title = title
        db.commit()
        return target


def delete_story(db: Session, room: Room, actor: dict[str, Any], story_id: str) -> None:
    with room_guard(room.id):
        room = _guarded_room(db, room)
        require_host(room, actor)
        target = repositories.get_story(db, story_id)
        if target is None or target.room_id != room.id:
            db.rollback()
            raise not_found("That story does not exist in this room")
        db.delete(target)
        db.commit()


def delete_room(db: Session, room: Room, actor: dict[str, Any]) -> str:
    with room_guard(room.id):
        room = _guarded_room(db, room)
        require_host(room, actor)
        code = room.code
        db.delete(room)
        db.commit()
        return code


def register_user(db: Session, email: str, name: str, password_hash: str) -> User:
    if repositories.get_user_by_email(db, email) is not None:
        raise bad_request("An account with that email already exists")
    try:
        return repositories.create_user(db, email, name.strip(), password_hash)
    except IntegrityError as exc:
        db.rollback()
        # Only the duplicate email race maps to the duplicate message.
        # Any other constraint failure is a real fault and surfaces (M8).
        if repositories.is_unique_violation(exc, "users.email", "users_email_key"):
            raise bad_request("An account with that email already exists") from None
        raise
