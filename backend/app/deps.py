"""Shared FastAPI dependencies for authentication."""

from typing import Any

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app import repositories, services
from app.database import get_db
from app.errors import not_found, unauthorized
from app.security import decode_token

bearer = HTTPBearer(auto_error=False)

ROOM_NOT_FOUND = "That room code does not exist"


def _resolve_actor(token: str, db: Session) -> dict[str, Any]:
    try:
        payload = decode_token(token)
    except jwt.PyJWTError:
        raise unauthorized("That sign in token is not valid") from None
    # A deleted account's token and a revoked token stop working at once,
    # with a 401 instead of a 500 deep in a route (M1, M16).
    if repositories.is_token_revoked(db, payload):
        raise unauthorized("That sign in token is not valid")
    if payload.get("scope") == "user":
        if repositories.get_user_by_id(db, str(payload.get("sub", ""))) is None:
            raise unauthorized("That sign in token is not valid")
    return payload


def get_actor(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Resolve the caller from a bearer token, or raise 401.

    Header only: tokens in URL query strings leak into access logs, proxy
    logs and browser history, and no shipped client uses them.
    """
    token = credentials.credentials if credentials else ""
    if not token:
        raise unauthorized()
    return _resolve_actor(token, db)


def get_optional_actor(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_db),
) -> dict[str, Any] | None:
    """Resolve the caller when a token is present, else None.

    Used by routes that work anonymously but behave differently for a
    signed in caller (joining a room records membership, SEC6). A present
    but invalid token is a 401, not a silent downgrade to anonymous: an
    expired session joining as a guest with no membership and no signal
    is confusing and loses the account's seat (M9).
    """
    if not credentials:
        if request.headers.get("authorization"):
            raise unauthorized("That sign in token is not valid")
        return None
    return _resolve_actor(credentials.credentials, db)


def get_room_actor(
    code: str,
    actor: dict[str, Any] = Depends(get_actor),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Resolve the caller for a /rooms/{code} route.

    Guest tokens are bound to the room they were issued for. User tokens
    need a membership record (SEC6). A missing room, an expired room, a
    guest token for another room and a non-member account all answer the
    same 404, so probing cannot tell whether a code exists (H6).
    """
    if actor.get("scope") == "guest" and actor.get("room") != code.upper():
        raise not_found(ROOM_NOT_FOUND)
    room = repositories.get_room_by_code(db, code)
    if room is None or services.room_expired(room):
        raise not_found(ROOM_NOT_FOUND)
    if actor.get("scope") == "user" and not services.is_room_member(db, room, actor):
        raise not_found(ROOM_NOT_FOUND)
    return actor


def get_user_actor(actor: dict[str, Any] = Depends(get_actor)) -> dict[str, Any]:
    if actor.get("scope") != "user":
        raise unauthorized("A host account is required for that action")
    return actor
