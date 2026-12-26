"""Room, story and voting routes."""

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app import repositories, schemas, services
from app.config import get_settings
from app.database import get_db
from app.deps import get_optional_actor, get_room_actor, get_user_actor
from app.errors import AppError, bad_request
from app.events import bus, display_id
from app.rate_limit import limiter
from app.security import create_guest_token, new_guest_subject

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/rooms", tags=["rooms"])


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


async def _check_mutation_limit(request: Request, code: str, actor: dict[str, Any]) -> None:
    """Rate limit the REST room mutation routes (SEC2).

    Every mutation also triggers a full room broadcast, so an unlimited
    REST surface lets one cheap token generate unbounded database work and
    fan-out. Buckets are per address and room, and per participant, so a
    distributed caller still meets a bound. The limiter runs in a thread
    so a sync Redis call never blocks the event loop (M3).
    """
    settings = get_settings()
    await limiter.check_async(
        f"room-mutation:{_client_key(request)}:{code.upper()}",
        settings.room_mutation_rate_limit,
    )
    await limiter.check_async(
        f"room-mutation-user:{code.upper()}:{actor.get('sub', '')}",
        settings.room_mutation_rate_limit,
    )


@router.post("", status_code=201)
async def create_room(
    payload: schemas.CreateRoomRequest,
    request: Request,
    db: Session = Depends(get_db),
    actor: dict[str, Any] = Depends(get_user_actor),
) -> dict[str, Any]:
    settings = get_settings()
    await limiter.check_async(f"rooms:{_client_key(request)}", settings.room_rate_limit)
    await limiter.check_async(f"rooms-user:{actor['sub']}", settings.room_rate_limit)

    def _create() -> Any:
        # Per user quota on top of the rate limits (M16).
        if repositories.count_rooms_for_user(db, str(actor["sub"])) >= settings.max_rooms_per_user:
            raise AppError(403, "room_quota", "This account has reached its room limit")
        return repositories.create_room(
            db, payload.name, str(actor["sub"]), host_name=str(actor["name"])
        )

    room = await asyncio.to_thread(_create)
    # No subscribers can exist yet, so build without publishing (L6).
    state = await services.build_state(db, room, actor)
    return {"room": state["room"], "state": state}


@router.post("/join")
async def join_room(
    payload: schemas.JoinRoomRequest,
    request: Request,
    db: Session = Depends(get_db),
    actor: dict[str, Any] | None = Depends(get_optional_actor),
) -> dict[str, Any]:
    settings = get_settings()
    await limiter.check_async(f"join:{_client_key(request)}", settings.auth_rate_limit)
    # Per room join bucket too, so distributed joins against one room are
    # bounded, not only joins from one address (H2).
    await limiter.check_async(f"join-room:{payload.code.upper()}", settings.join_room_rate_limit)
    room = await asyncio.to_thread(services.require_room, db, payload.code)

    def _join() -> str:
        # A guest may not take the host's display name (M9). The host
        # rejoining under their own name is fine.
        if (
            room.host is not None
            and payload.name.lower() == room.host.name.strip().lower()
            and not (actor is not None and actor.get("sub") == room.host_id)
        ):
            raise bad_request("That name belongs to the host. Pick another name.")
        subject = new_guest_subject(room.code)
        # Seat first, token second: a full room issues no identity (H2).
        services.seat_participant(db, room, subject, payload.name, "guest")
        if actor is not None and actor.get("scope") == "user":
            # Joining while signed in records the account's membership of
            # the room, which is what later admits its user token (SEC6),
            # and seats the account identity as well.
            repositories.add_room_member(db, room.id, str(actor["sub"]))
            services.seat_participant(db, room, str(actor["sub"]), str(actor["name"]), "user")
        return create_guest_token(room.code, payload.name, subject)

    token = await asyncio.to_thread(_join)
    # Tell existing clients someone joined (L6). Presence fills in when
    # the guest's socket connects.
    state = await services.broadcast_state(db, room)
    return {"access_token": token, "room": state["room"], "state": state}


@router.get("/{code}")
async def get_room(
    code: str,
    request: Request,
    db: Session = Depends(get_db),
    actor: dict[str, Any] = Depends(get_room_actor),
) -> dict[str, Any]:
    # Rate limited like every other room route: an unrated read was the
    # room existence probing path (H6).
    await limiter.check_async(
        f"room-read:{_client_key(request)}:{actor.get('sub', '')}",
        get_settings().room_mutation_rate_limit,
    )
    room = await asyncio.to_thread(services.require_room, db, code)
    return await services.build_state(db, room, actor)


@router.delete("/{code}")
async def delete_room(
    code: str,
    request: Request,
    db: Session = Depends(get_db),
    actor: dict[str, Any] = Depends(get_room_actor),
) -> dict[str, str]:
    await _check_mutation_limit(request, code, actor)
    room = await asyncio.to_thread(services.require_room, db, code)
    deleted_code = await asyncio.to_thread(services.delete_room, db, room, actor)
    try:
        await bus.publish(
            f"room:{deleted_code}",
            {"type": "error", "code": "room_closed", "message": "This room was closed"},
        )
    except Exception:
        logger.warning("Room close broadcast failed for %s", deleted_code)
    return {"status": "ok"}


@router.delete("/{code}/participants/{participant_id}")
async def kick_participant(
    code: str,
    participant_id: str,
    request: Request,
    db: Session = Depends(get_db),
    actor: dict[str, Any] = Depends(get_room_actor),
) -> dict[str, Any]:
    """Host removes a participant and revokes their token (M16)."""
    await _check_mutation_limit(request, code, actor)
    room = await asyncio.to_thread(services.require_room, db, code)

    def _kick() -> str:
        services.require_host(room, actor)
        for participant in repositories.list_participants(db, room.id):
            if display_id(participant.participant_key, room.code) == participant_id:
                if participant.participant_key == room.host_id:
                    raise bad_request("The host cannot be removed")
                key = participant.participant_key
                # A kicked account loses membership too, so a fresh login
                # does not walk straight back in.
                from app import models

                db.query(models.RoomMember).filter(
                    models.RoomMember.room_id == room.id,
                    models.RoomMember.user_id == key,
                ).delete(synchronize_session="fetch")
                db.commit()
                repositories.delete_participant(db, participant)
                repositories.revoke_subject_before(db, key)
                return key
        raise bad_request("That participant is not in this room")

    key = await asyncio.to_thread(_kick)
    try:
        await bus.remove_presence(room.code, key)
    except Exception:
        logger.warning("Presence removal after kick failed for %s", room.code)
    return await services.broadcast_state(db, room, actor)


@router.post("/{code}/stories", status_code=201)
async def add_story(
    code: str,
    payload: schemas.CreateStoryRequest,
    request: Request,
    db: Session = Depends(get_db),
    actor: dict[str, Any] = Depends(get_room_actor),
) -> dict[str, Any]:
    await _check_mutation_limit(request, code, actor)
    room = await asyncio.to_thread(services.require_room, db, code)
    await asyncio.to_thread(services.add_story, db, room, actor, payload.title)
    return await services.broadcast_state(db, room, actor)


@router.patch("/{code}/stories/{story_id}")
async def update_story(
    code: str,
    story_id: str,
    payload: schemas.CreateStoryRequest,
    request: Request,
    db: Session = Depends(get_db),
    actor: dict[str, Any] = Depends(get_room_actor),
) -> dict[str, Any]:
    await _check_mutation_limit(request, code, actor)
    room = await asyncio.to_thread(services.require_room, db, code)
    await asyncio.to_thread(services.update_story, db, room, actor, story_id, payload.title)
    return await services.broadcast_state(db, room, actor)


@router.delete("/{code}/stories/{story_id}")
async def delete_story(
    code: str,
    story_id: str,
    request: Request,
    db: Session = Depends(get_db),
    actor: dict[str, Any] = Depends(get_room_actor),
) -> dict[str, Any]:
    await _check_mutation_limit(request, code, actor)
    room = await asyncio.to_thread(services.require_room, db, code)
    await asyncio.to_thread(services.delete_story, db, room, actor, story_id)
    return await services.broadcast_state(db, room, actor)


@router.post("/{code}/stories/{story_id}/activate")
async def activate_story(
    code: str,
    story_id: str,
    request: Request,
    db: Session = Depends(get_db),
    actor: dict[str, Any] = Depends(get_room_actor),
) -> dict[str, Any]:
    await _check_mutation_limit(request, code, actor)
    room = await asyncio.to_thread(services.require_room, db, code)
    await asyncio.to_thread(services.activate_story, db, room, actor, story_id)
    return await services.broadcast_state(db, room, actor)


@router.post("/{code}/vote")
async def vote(
    code: str,
    payload: schemas.VoteRequest,
    request: Request,
    db: Session = Depends(get_db),
    actor: dict[str, Any] = Depends(get_room_actor),
) -> dict[str, Any]:
    await _check_mutation_limit(request, code, actor)
    room = await asyncio.to_thread(services.require_room, db, code)
    await asyncio.to_thread(services.cast_vote, db, room, actor, payload.value)
    return await services.broadcast_state(db, room, actor)


@router.delete("/{code}/vote")
async def retract_vote(
    code: str,
    request: Request,
    db: Session = Depends(get_db),
    actor: dict[str, Any] = Depends(get_room_actor),
) -> dict[str, Any]:
    await _check_mutation_limit(request, code, actor)
    room = await asyncio.to_thread(services.require_room, db, code)
    await asyncio.to_thread(services.retract_vote, db, room, actor)
    return await services.broadcast_state(db, room, actor)


@router.post("/{code}/reveal")
async def reveal(
    code: str,
    request: Request,
    db: Session = Depends(get_db),
    actor: dict[str, Any] = Depends(get_room_actor),
) -> dict[str, Any]:
    await _check_mutation_limit(request, code, actor)
    room = await asyncio.to_thread(services.require_room, db, code)
    await asyncio.to_thread(services.reveal_votes, db, room, actor)
    return await services.broadcast_state(db, room, actor)


@router.post("/{code}/reset")
async def reset(
    code: str,
    request: Request,
    db: Session = Depends(get_db),
    actor: dict[str, Any] = Depends(get_room_actor),
) -> dict[str, Any]:
    await _check_mutation_limit(request, code, actor)
    room = await asyncio.to_thread(services.require_room, db, code)
    await asyncio.to_thread(services.reset_round, db, room, actor)
    return await services.broadcast_state(db, room, actor)
