"""Data access functions. Routes and services never write queries directly."""

import secrets
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app import models

# No 0/O or 1/I: room codes get read aloud and typed by hand (L3). The
# remaining 32 symbols over six characters still give about a billion
# codes, and joining is rate limited.
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def is_unique_violation(exc: IntegrityError, *needles: str) -> bool:
    """Whether an IntegrityError is the expected unique constraint (M8).

    Matches the constraint name on Postgres and the column list SQLite
    reports, so unrelated constraint failures are never swallowed as the
    expected race.
    """
    detail = f"{exc.orig} {getattr(exc.orig, 'diag', '')}".lower()
    constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", "") or ""
    detail = f"{detail} {constraint}".lower()
    return any(needle.lower() in detail for needle in needles)


def get_user_by_email(db: Session, email: str) -> models.User | None:
    return db.query(models.User).filter(models.User.email == email.lower()).first()


def get_user_by_id(db: Session, user_id: str) -> models.User | None:
    return db.query(models.User).filter(models.User.id == user_id).first()


def create_user(db: Session, email: str, name: str, password_hash: str) -> models.User:
    user = models.User(email=email.lower(), name=name, password_hash=password_hash)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def get_room_by_code(db: Session, code: str) -> models.Room | None:
    return db.query(models.Room).filter(models.Room.code == code.upper()).first()


def generate_room_code(db: Session) -> str:
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        if get_room_by_code(db, code) is None:
            return code


def create_room(db: Session, name: str, host_id: str | None, host_name: str = "") -> models.Room:
    # Retry on a code collision (M8): the existence check and the insert
    # are not atomic, so a concurrent creator can take the code between
    # them. Only a code unique violation retries; anything else raises.
    last_error: IntegrityError | None = None
    for _ in range(10):
        room = models.Room(code=generate_room_code(db), name=name, host_id=host_id)
        db.add(room)
        try:
            db.flush()
            if host_id is not None:
                # The host is the room's first member (SEC6) and its first
                # seated participant (H2).
                db.add(models.RoomMember(room_id=room.id, user_id=host_id))
                db.add(
                    models.RoomParticipant(
                        room_id=room.id,
                        participant_key=host_id,
                        name=host_name or "Host",
                        scope="user",
                    )
                )
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            if not is_unique_violation(exc, "rooms.code", "rooms_code_key", "uq_rooms_code"):
                raise
            last_error = exc
            continue
        db.refresh(room)
        return room
    assert last_error is not None
    raise last_error


def count_rooms_for_user(db: Session, user_id: str) -> int:
    return db.query(models.Room).filter(models.Room.host_id == user_id).count()


def is_room_member(db: Session, room_id: str, user_id: str) -> bool:
    return (
        db.query(models.RoomMember)
        .filter(models.RoomMember.room_id == room_id, models.RoomMember.user_id == user_id)
        .first()
        is not None
    )


def add_room_member(db: Session, room_id: str, user_id: str) -> None:
    """Record a registered account's membership of a room, once (SEC6)."""
    if is_room_member(db, room_id, user_id):
        return
    db.add(models.RoomMember(room_id=room_id, user_id=user_id))
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        # Only the concurrent-join race is swallowed. A foreign key
        # failure means the user or room is gone and must surface (M8).
        if not is_unique_violation(
            exc, "uq_member_per_room", "room_members.room_id, room_members.user_id"
        ):
            raise


def list_stories(db: Session, room_id: str) -> list[models.Story]:
    return (
        db.query(models.Story)
        .filter(models.Story.room_id == room_id)
        .order_by(models.Story.position)
        .all()
    )


def count_stories(db: Session, room_id: str) -> int:
    return db.query(models.Story).filter(models.Story.room_id == room_id).count()


def get_story(db: Session, story_id: str) -> models.Story | None:
    return db.query(models.Story).filter(models.Story.id == story_id).first()


def get_active_story(db: Session, room_id: str) -> models.Story | None:
    return (
        db.query(models.Story)
        .filter(models.Story.room_id == room_id, models.Story.status.in_(["active", "revealed"]))
        .order_by(models.Story.position.desc())
        .first()
    )


def lock_room(db: Session, room_id: str) -> models.Room | None:
    """Lock the room row for the rest of the transaction.

    Serializes guarded room writes on databases with row locks. On SQLite
    this is a plain read; services also hold a per room process lock, and
    the SQLite write lock with busy timeout serializes the write itself.
    """
    return (
        db.query(models.Room)
        .filter(models.Room.id == room_id)
        .with_for_update()
        .populate_existing()
        .first()
    )


def create_story(db: Session, room_id: str, title: str, commit: bool = True) -> models.Story:
    # Position is max(position) + 1, retried against the unique constraint on
    # (room_id, position): a concurrent creator that commits first makes our
    # position stale, the constraint rejects the insert, and we recompute
    # instead of landing a duplicate position. Inside a room lock the
    # caller passes commit=False and owns the transaction (H4).
    if not commit:
        max_position = (
            db.query(func.max(models.Story.position))
            .filter(models.Story.room_id == room_id)
            .scalar()
        )
        story = models.Story(
            room_id=room_id,
            title=title,
            position=0 if max_position is None else max_position + 1,
        )
        db.add(story)
        db.flush()
        return story
    last_error: Exception | None = None
    for _ in range(20):
        max_position = (
            db.query(func.max(models.Story.position))
            .filter(models.Story.room_id == room_id)
            .scalar()
        )
        position = 0 if max_position is None else max_position + 1
        story = models.Story(room_id=room_id, title=title, position=position)
        db.add(story)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            last_error = exc
            continue
        except OperationalError as exc:
            db.rollback()
            if "locked" not in str(exc).lower():
                raise
            last_error = exc
            continue
        db.refresh(story)
        return story
    assert last_error is not None
    raise last_error


def list_votes(db: Session, story_id: str) -> list[models.Vote]:
    return db.query(models.Vote).filter(models.Vote.story_id == story_id).all()


def count_votes(db: Session, story_id: str) -> int:
    return db.query(models.Vote).filter(models.Vote.story_id == story_id).count()


def find_vote(db: Session, story_id: str, participant_key: str) -> models.Vote | None:
    return (
        db.query(models.Vote)
        .filter(
            models.Vote.story_id == story_id,
            models.Vote.participant_key == participant_key,
        )
        .first()
    )


def upsert_vote(
    db: Session,
    story_id: str,
    participant_key: str,
    participant_name: str,
    value: str,
    commit: bool = True,
) -> models.Vote:
    vote = find_vote(db, story_id, participant_key)
    if vote is not None:
        vote.value = value
        vote.participant_name = participant_name
        if commit:
            db.commit()
            db.refresh(vote)
        else:
            db.flush()
        return vote
    vote = models.Vote(
        story_id=story_id,
        participant_key=participant_key,
        participant_name=participant_name,
        value=value,
    )
    db.add(vote)
    if not commit:
        db.flush()
        return vote
    try:
        db.commit()
    except IntegrityError:
        # A concurrent first vote from the same participant won the insert
        # race and hit the unique constraint on our side. Roll back and fall
        # back to updating the row the winner created, so the vote still
        # lands instead of escaping as a 500 or a silently lost vote.
        db.rollback()
        vote = find_vote(db, story_id, participant_key)
        if vote is None:
            raise
        vote.value = value
        vote.participant_name = participant_name
        db.commit()
    db.refresh(vote)
    return vote


def delete_votes_for_story(db: Session, story_id: str, commit: bool = True) -> None:
    db.query(models.Vote).filter(models.Vote.story_id == story_id).delete()
    if commit:
        db.commit()
    else:
        db.flush()


def delete_vote(db: Session, story_id: str, participant_key: str) -> bool:
    deleted = (
        db.query(models.Vote)
        .filter(
            models.Vote.story_id == story_id,
            models.Vote.participant_key == participant_key,
        )
        .delete()
    )
    db.commit()
    return bool(deleted)


# ---- Participants (H2) ----


def get_participant(
    db: Session, room_id: str, participant_key: str
) -> models.RoomParticipant | None:
    return (
        db.query(models.RoomParticipant)
        .filter(
            models.RoomParticipant.room_id == room_id,
            models.RoomParticipant.participant_key == participant_key,
        )
        .first()
    )


def list_participants(db: Session, room_id: str) -> list[models.RoomParticipant]:
    return db.query(models.RoomParticipant).filter(models.RoomParticipant.room_id == room_id).all()


def count_participants(db: Session, room_id: str) -> int:
    return (
        db.query(models.RoomParticipant).filter(models.RoomParticipant.room_id == room_id).count()
    )


def prune_expired_guest_participants(db: Session, room_id: str, lifetime_minutes: int) -> None:
    """Drop guest seats idle past the guest token lifetime. Flush only."""
    cutoff = datetime.now(UTC) - timedelta(minutes=lifetime_minutes)
    guests = (
        db.query(models.RoomParticipant)
        .filter(
            models.RoomParticipant.room_id == room_id,
            models.RoomParticipant.scope == "guest",
        )
        .all()
    )
    for guest in guests:
        last_seen = guest.last_seen_at
        if last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=UTC)
        if last_seen < cutoff:
            db.delete(guest)
    db.flush()


def add_participant(
    db: Session, room_id: str, participant_key: str, name: str, scope: str
) -> models.RoomParticipant:
    participant = models.RoomParticipant(
        room_id=room_id, participant_key=participant_key, name=name, scope=scope
    )
    db.add(participant)
    db.flush()
    return participant


def touch_participant(db: Session, participant: models.RoomParticipant, name: str) -> None:
    participant.name = name
    participant.last_seen_at = datetime.now(UTC)
    db.flush()


def delete_participant(db: Session, participant: models.RoomParticipant) -> None:
    db.delete(participant)
    db.commit()


# ---- Token revocation (M16) ----


def revoke_token(db: Session, subject: str, jti: str | None) -> None:
    db.add(models.TokenRevocation(subject=subject, jti=jti))
    db.commit()


def revoke_subject_before(db: Session, subject: str, cutoff: float | None = None) -> None:
    db.add(
        models.TokenRevocation(
            subject=subject, revoked_before=cutoff if cutoff is not None else time.time()
        )
    )
    db.commit()


def is_token_revoked(db: Session, payload: dict) -> bool:
    subject = str(payload.get("sub", ""))
    jti = payload.get("jti")
    iat = payload.get("iat")
    conditions = []
    if jti:
        conditions.append(models.TokenRevocation.jti == jti)
    if isinstance(iat, (int, float)):
        conditions.append(
            (models.TokenRevocation.subject == subject)
            & (models.TokenRevocation.revoked_before.isnot(None))
            & (models.TokenRevocation.revoked_before > float(iat))
        )
    if not conditions:
        return False
    return db.query(models.TokenRevocation).filter(or_(*conditions)).first() is not None


def prune_revocations(db: Session, max_age_days: int = 8) -> None:
    cutoff = datetime.now(UTC) - timedelta(days=max_age_days)
    rows = db.query(models.TokenRevocation).all()
    for row in rows:
        created = row.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if created < cutoff:
            db.delete(row)
    db.commit()
