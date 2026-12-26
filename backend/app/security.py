"""Password hashing and JSON Web Token helpers."""

import re
import threading
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any
from uuid import uuid4

import bcrypt
import jwt

from app.config import get_settings

settings = get_settings()

# Pinned in code (H1). The jwt_algorithm setting exists only so a wrong
# value fails startup; it is never consulted here.
JWT_ALGORITHM = "HS256"
ALLOWED_SCOPES = ("user", "guest")
ROOM_CODE_RE = re.compile(r"^[A-Z0-9]{6}\Z")
# Longest token this app will ever honour, whatever the claims say. The
# settings cap minting at seven days; one day of slack covers clock skew
# between the minting and verifying process.
MAX_TOKEN_LIFETIME_SECONDS = 8 * 24 * 3600


def hash_password(password: str) -> str:
    """Hash a plain text password with bcrypt."""
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str) -> bool:
    """Check a plain text password against a stored hash."""
    try:
        return bcrypt.checkpw(password.encode(), password_hash.encode())
    except ValueError:
        return False


# Bcrypt hash of a throwaway password, computed on first use instead of at
# import time (L4). The login route verifies against this when the email
# is unknown, so the unknown-email path pays the same bcrypt cost as the
# wrong-password path and response timing does not reveal whether an
# account exists.
@lru_cache(maxsize=1)
def dummy_password_hash() -> str:
    return bcrypt.hashpw(b"dummy-password-for-timing-parity", bcrypt.gensalt()).decode()


def __getattr__(name: str) -> Any:
    # Backwards compatible lazy access for the old module constant.
    if name == "DUMMY_PASSWORD_HASH":
        return dummy_password_hash()
    raise AttributeError(name)


# Cap concurrent bcrypt work (M2). Bcrypt is deliberately expensive, so an
# unbounded login flood can saturate every CPU core; queueing past this
# many hashes keeps the rest of the API responsive.
_bcrypt_slots = threading.BoundedSemaphore(max(1, settings.bcrypt_concurrency))


def hash_password_limited(password: str) -> str:
    with _bcrypt_slots:
        return hash_password(password)


def verify_password_limited(password: str, password_hash: str) -> bool:
    with _bcrypt_slots:
        return verify_password(password, password_hash)


def create_token(subject: str, name: str, scope: str, minutes: int, room_code: str = "") -> str:
    """Create a signed access token."""
    if scope not in ALLOWED_SCOPES:
        raise ValueError(f"Unknown token scope {scope!r}")
    # Float timestamps: revocation cutoffs compare against iat, and
    # second granularity would either spare a token minted in the same
    # second as a password change or revoke the fresh one issued after it.
    now = datetime.now(UTC).timestamp()
    payload: dict[str, Any] = {
        "sub": subject,
        "name": name,
        "scope": scope,
        "room": room_code,
        "jti": uuid4().hex,
        "iat": now,
        "exp": now + timedelta(minutes=minutes).total_seconds(),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=JWT_ALGORITHM)


def _invalid(message: str) -> jwt.InvalidTokenError:
    return jwt.InvalidTokenError(message)


def validate_claims(payload: dict[str, Any]) -> dict[str, Any]:
    """Fail closed on any claim shape this app did not mint (M1).

    A valid signature is not enough: an unknown scope, a missing name or a
    guest token without its room must be refused here, once, instead of
    passing room checks by default or raising KeyError deep in a route.
    """
    for claim in ("sub", "name", "scope", "room", "iat", "exp"):
        if claim not in payload:
            raise _invalid(f"Token is missing the {claim} claim")
    sub, name, scope, room = payload["sub"], payload["name"], payload["scope"], payload["room"]
    if not isinstance(sub, str) or not 1 <= len(sub) <= 128:
        raise _invalid("Token subject is not valid")
    if not isinstance(name, str) or not name.strip() or len(name) > 80:
        raise _invalid("Token name is not valid")
    if scope not in ALLOWED_SCOPES:
        raise _invalid("Token scope is not recognised")
    if not isinstance(room, str):
        raise _invalid("Token room is not valid")
    if scope == "guest":
        if not ROOM_CODE_RE.match(room):
            raise _invalid("Guest token is not bound to a room")
        if not sub.startswith(f"guest:{room}:"):
            raise _invalid("Guest token subject does not match its room")
    elif room != "":
        raise _invalid("User token must not carry a room claim")
    iat, exp = payload["iat"], payload["exp"]
    if not isinstance(iat, (int, float)) or not isinstance(exp, (int, float)):
        raise _invalid("Token timestamps are not valid")
    if exp <= iat or exp - iat > MAX_TOKEN_LIFETIME_SECONDS:
        raise _invalid("Token lifetime is not valid")
    jti = payload.get("jti")
    if jti is not None and (not isinstance(jti, str) or not 1 <= len(jti) <= 64):
        raise _invalid("Token id is not valid")
    return payload


def decode_token(token: str) -> dict[str, Any]:
    """Decode and verify a signed access token, claims included."""
    payload = jwt.decode(
        token,
        settings.jwt_secret,
        algorithms=[JWT_ALGORITHM],
        options={"require": ["exp", "iat", "sub"]},
    )
    return validate_claims(payload)


def create_user_token(user_id: str, name: str) -> str:
    return create_token(user_id, name, "user", settings.access_token_minutes)


def new_guest_subject(room_code: str) -> str:
    # The random component keeps two guests who typed the same display name
    # as separate identities; the name lives only in the name claim.
    return f"guest:{room_code}:{uuid4().hex}"


def create_guest_token(room_code: str, name: str, subject: str | None = None) -> str:
    return create_token(
        subject or new_guest_subject(room_code),
        name,
        "guest",
        settings.guest_token_minutes,
        room_code,
    )
