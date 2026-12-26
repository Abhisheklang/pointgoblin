"""Registration, sign in and websocket ticket routes."""

import asyncio
import hashlib
import logging
import threading
import time
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app import repositories, schemas, services
from app.config import get_settings
from app.database import get_db
from app.deps import get_actor, get_user_actor
from app.errors import AppError, not_found, unauthorized
from app.events import bus
from app.rate_limit import limiter
from app.security import (
    create_user_token,
    dummy_password_hash,
    hash_password,
    verify_password,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])

# Cap concurrent bcrypt work (M2): hashing is deliberately expensive, so
# an unbounded login flood must not saturate every core.
_bcrypt_slots = threading.BoundedSemaphore(max(1, get_settings().bcrypt_concurrency))


def _hash(password: str) -> str:
    with _bcrypt_slots:
        return hash_password(password)


def _verify(password: str, password_hash: str) -> bool:
    with _bcrypt_slots:
        return verify_password(password, password_hash)


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.post("/register", response_model=schemas.TokenResponse, status_code=201)
def register(
    payload: schemas.RegisterRequest, request: Request, db: Session = Depends(get_db)
) -> schemas.TokenResponse:
    # Separate buckets per action (M2), so a login flood from one address
    # does not lock out registrations from the same shared NAT, or the
    # reverse.
    limiter.check(f"register:{_client_key(request)}", get_settings().auth_rate_limit)
    user = services.register_user(db, payload.email, payload.name, _hash(payload.password))
    # Log the id, never the email address (M11).
    logger.info("New host account registered: %s", user.id)
    return schemas.TokenResponse(access_token=create_user_token(user.id, user.name), name=user.name)


@router.post("/login", response_model=schemas.TokenResponse)
def login(
    payload: schemas.LoginRequest, request: Request, db: Session = Depends(get_db)
) -> schemas.TokenResponse:
    settings = get_settings()
    limiter.check(f"login:{_client_key(request)}", settings.auth_rate_limit)
    # Per account bucket as well as per address, so distributed credential
    # stuffing against one email is bounded (M2). The key is a hash, so
    # the address itself never lands in Redis.
    account_key = hashlib.sha256(payload.email.encode()).hexdigest()[:32]
    limiter.check(f"login-account:{account_key}", settings.login_account_rate_limit)
    user = repositories.get_user_by_email(db, payload.email)
    if user is None:
        # Pay the same bcrypt cost as a wrong password for a real account,
        # so timing does not disclose whether the email is registered.
        _verify(payload.password, dummy_password_hash())
        raise unauthorized("Email or password is not correct")
    if not _verify(payload.password, user.password_hash):
        raise unauthorized("Email or password is not correct")
    return schemas.TokenResponse(access_token=create_user_token(user.id, user.name), name=user.name)


@router.post("/logout")
def logout(
    actor: dict[str, Any] = Depends(get_actor), db: Session = Depends(get_db)
) -> dict[str, str]:
    """Revoke the presented token (M16). Other sessions keep working."""
    if actor.get("jti"):
        repositories.revoke_token(db, str(actor["sub"]), str(actor["jti"]))
    else:
        repositories.revoke_subject_before(db, str(actor["sub"]))
    return {"status": "ok"}


@router.post("/password", response_model=schemas.TokenResponse)
def change_password(
    payload: schemas.ChangePasswordRequest,
    actor: dict[str, Any] = Depends(get_user_actor),
    db: Session = Depends(get_db),
) -> schemas.TokenResponse:
    user = repositories.get_user_by_id(db, str(actor["sub"]))
    if user is None or not _verify(payload.current_password, user.password_hash):
        raise unauthorized("Email or password is not correct")
    user.password_hash = _hash(payload.new_password)
    db.commit()
    # Every token issued before now stops working, including the one that
    # authorised this change. The response carries a fresh token.
    repositories.revoke_subject_before(db, user.id, time.time())
    return schemas.TokenResponse(access_token=create_user_token(user.id, user.name), name=user.name)


@router.delete("/account")
def delete_account(
    payload: schemas.DeleteAccountRequest,
    actor: dict[str, Any] = Depends(get_user_actor),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    user = repositories.get_user_by_id(db, str(actor["sub"]))
    if user is None or not _verify(payload.password, user.password_hash):
        raise unauthorized("Email or password is not correct")
    # Rooms the account hosted stay open without a host until they expire;
    # memberships cascade with the user row, seats are removed by key.
    from app import models

    db.query(models.Room).filter(models.Room.host_id == user.id).update(
        {"host_id": None}, synchronize_session="fetch"
    )
    db.query(models.RoomParticipant).filter(
        models.RoomParticipant.participant_key == user.id
    ).delete(synchronize_session="fetch")
    repositories.revoke_subject_before(db, user.id, time.time())
    db.delete(user)
    db.commit()
    logger.info("Host account deleted: %s", actor["sub"])
    return {"status": "ok"}


@router.post("/ws-ticket", response_model=schemas.WsTicketResponse)
async def ws_ticket(
    payload: schemas.WsTicketRequest,
    request: Request,
    actor: dict[str, Any] = Depends(get_actor),
    db: Session = Depends(get_db),
) -> schemas.WsTicketResponse:
    """Exchange a session token for a single use websocket ticket (H7).

    The frontend posts the room code with its bearer token and connects
    the socket with ?ticket= only, so the long lived token never appears
    in a URL or an access log. The ticket lives for ws_ticket_seconds
    (60 by default), is bound to this identity and this room, and is
    consumed atomically on connect.
    """
    settings = get_settings()
    await limiter.check_async(
        f"ws-ticket:{_client_key(request)}:{actor['sub']}",
        settings.room_mutation_rate_limit,
    )
    code = payload.room_code.upper()
    if actor.get("scope") == "guest" and actor.get("room") != code:
        raise not_found("That room code does not exist")

    def _check_room() -> None:
        room = services.require_room(db, code)
        if actor.get("scope") == "user" and not services.is_room_member(db, room, actor):
            raise not_found("That room code does not exist")

    await asyncio.to_thread(_check_room)
    ticket_payload = {
        "sub": actor["sub"],
        "name": actor["name"],
        "scope": actor["scope"],
        "room": actor.get("room", ""),
        "jti": actor.get("jti"),
        "iat": actor.get("iat"),
        "exp": actor.get("exp"),
        "room_code": code,
    }
    try:
        ticket = await bus.issue_ticket(ticket_payload, settings.ws_ticket_seconds)
    except Exception as exc:
        logger.warning("Websocket ticket issue failed (%s)", type(exc).__name__)
        raise AppError(
            503, "ticket_unavailable", "Could not start the live connection. Please retry."
        ) from None
    return schemas.WsTicketResponse(ticket=ticket, expires_in=settings.ws_ticket_seconds)
