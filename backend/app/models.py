"""SQLAlchemy models for users, rooms, stories and votes."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

STORY_STATUSES = ("pending", "active", "revealed", "done")
DECK_VALUES = ("0", "1", "2", "3", "5", "8", "13", "21", "?", "pass")


def new_id() -> str:
    return uuid.uuid4().hex


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(80))
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    rooms: Mapped[list["Room"]] = relationship(back_populates="host")
    memberships: Mapped[list["RoomMember"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class Room(Base):
    __tablename__ = "rooms"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    code: Mapped[str] = mapped_column(String(6), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    host_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    host: Mapped[User | None] = relationship(back_populates="rooms")
    stories: Mapped[list["Story"]] = relationship(
        back_populates="room", cascade="all, delete-orphan", order_by="Story.position"
    )
    members: Mapped[list["RoomMember"]] = relationship(
        back_populates="room", cascade="all, delete-orphan"
    )
    participants: Mapped[list["RoomParticipant"]] = relationship(
        back_populates="room", cascade="all, delete-orphan"
    )


class RoomMember(Base):
    """A registered account's membership of one room (SEC6).

    Guest participants are bound to a room by their token's room claim and
    need no record here. Registered (user-scope) tokens are not room bound,
    so a user token may only read or act in a room the account is a member
    of: the host (recorded at creation) or an account that joined the room
    while signed in.
    """

    __tablename__ = "room_members"
    __table_args__ = (UniqueConstraint("room_id", "user_id", name="uq_member_per_room"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    room_id: Mapped[str] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    room: Mapped[Room] = relationship(back_populates="members")
    user: Mapped[User] = relationship(back_populates="memberships")


class RoomParticipant(Base):
    """One voting identity seated in one room (H2).

    Every guest join, signed in join and room creation records a
    participant row, and voting requires one. The participant cap is
    enforced against these rows at join and at vote time, so minting fresh
    guest identities cannot stuff votes past the cap. Guest rows expire
    with the guest token lifetime, measured from last activity, so a room
    does not fill up forever with people who left hours ago.
    """

    __tablename__ = "room_participants"
    __table_args__ = (
        UniqueConstraint("room_id", "participant_key", name="uq_participant_per_room"),
        CheckConstraint("scope IN ('user', 'guest')", name="ck_participant_scope"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    room_id: Mapped[str] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"), index=True)
    participant_key: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(80))
    scope: Mapped[str] = mapped_column(String(8), default="guest")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    room: Mapped[Room] = relationship(back_populates="participants")


class TokenRevocation(Base):
    """A revoked token id, or every token for a subject issued before a time.

    Logout records the token's jti. Password change and account deletion
    record the subject with a cutoff, which also covers tokens minted
    before jti existed. Rows are pruned once they are older than the
    longest token lifetime.
    """

    __tablename__ = "token_revocations"
    __table_args__ = (Index("ix_revocation_subject", "subject"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    subject: Mapped[str] = mapped_column(String(128))
    jti: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    revoked_before: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Story(Base):
    __tablename__ = "stories"
    __table_args__ = (
        UniqueConstraint("room_id", "position", name="uq_story_position_per_room"),
        CheckConstraint(
            "status IN ('pending', 'active', 'revealed', 'done')", name="ck_story_status"
        ),
        CheckConstraint("position >= 0", name="ck_story_position"),
        Index("ix_story_room_status_position", "room_id", "status", "position"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    room_id: Mapped[str] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    position: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    room: Mapped[Room] = relationship(back_populates="stories")
    votes: Mapped[list["Vote"]] = relationship(back_populates="story", cascade="all, delete-orphan")


class Vote(Base):
    __tablename__ = "votes"
    __table_args__ = (
        UniqueConstraint("story_id", "participant_key", name="uq_vote_per_story"),
        CheckConstraint(
            "value IN ('0', '1', '2', '3', '5', '8', '13', '21', '?', 'pass')",
            name="ck_vote_value",
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    story_id: Mapped[str] = mapped_column(ForeignKey("stories.id", ondelete="CASCADE"), index=True)
    participant_key: Mapped[str] = mapped_column(String(128))
    participant_name: Mapped[str] = mapped_column(String(80))
    value: Mapped[str] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    story: Mapped[Story] = relationship(back_populates="votes")
