"""Request and response schemas."""

import re

from pydantic import BaseModel, ConfigDict, Field, field_validator

# The end anchor is \Z, not $: in Python $ also matches just before a
# trailing newline, which let "a@b.com\n" validate as a distinct email
# from "a@b.com" (PG-A4). Labels may not start or end with a hyphen and
# consecutive dots are refused (M9); this is a shape check, not proof of
# ownership, which needs a verification mail this app does not send yet.
EMAIL_RE = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
    r"(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+"
    r"\Z"
)

# bcrypt hashes at most 72 bytes of password; bcrypt 5.x raises ValueError
# past that instead of truncating. The cap is on UTF-8 byte length, not
# character count, so a multibyte password counts every byte it encodes to.
MAX_PASSWORD_BYTES = 72


def check_password_byte_length(value: str) -> str:
    if len(value.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise ValueError("Password must be at most 72 bytes")
    return value


def check_email(value: str) -> str:
    # Reject surrounding whitespace outright instead of normalising it
    # away: a stripped twin would silently alias an existing account, and
    # a stored newline splits log lines (PG-A4).
    if value != value.strip() or not EMAIL_RE.match(value):
        raise ValueError("Enter a valid email address")
    local, _, domain = value.partition("@")
    if len(local) > 64 or "." not in domain or len(domain.rsplit(".", 1)[1]) < 2:
        raise ValueError("Enter a valid email address")
    return value.lower()


def check_name(value: str, label: str = "Name") -> str:
    """Strip a display name and refuse a blank one (M9)."""
    value = value.strip()
    if not value:
        raise ValueError(f"{label} must not be blank")
    return value


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RegisterRequest(_Request):
    email: str = Field(min_length=3, max_length=255)
    name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=8, max_length=128)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        return check_email(value)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return check_name(value)

    @field_validator("password")
    @classmethod
    def check_password_bytes(cls, value: str) -> str:
        return check_password_byte_length(value)


class LoginRequest(_Request):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        return check_email(value)

    @field_validator("password")
    @classmethod
    def check_password_bytes(cls, value: str) -> str:
        return check_password_byte_length(value)


class ChangePasswordRequest(_Request):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)

    @field_validator("current_password", "new_password")
    @classmethod
    def check_password_bytes(cls, value: str) -> str:
        return check_password_byte_length(value)


class DeleteAccountRequest(_Request):
    password: str = Field(min_length=1, max_length=128)

    @field_validator("password")
    @classmethod
    def check_password_bytes(cls, value: str) -> str:
        return check_password_byte_length(value)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    name: str


class WsTicketRequest(_Request):
    room_code: str = Field(min_length=6, max_length=6)

    @field_validator("room_code")
    @classmethod
    def validate_room_code(cls, value: str) -> str:
        value = value.strip().upper()
        if len(value) != 6 or not value.isalnum():
            raise ValueError("Room code must be six letters or digits")
        return value


class WsTicketResponse(BaseModel):
    ticket: str
    expires_in: int


class CreateRoomRequest(_Request):
    name: str = Field(min_length=1, max_length=120)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return check_name(value, "Room name")


class JoinRoomRequest(_Request):
    code: str = Field(min_length=6, max_length=6)
    name: str = Field(min_length=1, max_length=80)

    @field_validator("code")
    @classmethod
    def validate_code(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return check_name(value)


class CreateStoryRequest(_Request):
    title: str = Field(min_length=1, max_length=200)

    @field_validator("title")
    @classmethod
    def check_title(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Story title must not be blank")
        return value


class VoteRequest(_Request):
    value: str = Field(min_length=1, max_length=8)
