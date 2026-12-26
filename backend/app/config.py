"""Application settings loaded from environment variables."""

import logging
import os
from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

KNOWN_DEFAULT_JWT_SECRETS = {
    "change-me-in-production",
    "local-development-secret-change-me",
    # The placeholder that shipped in .env.example before the SEC1 fix, and
    # its replacement. Both are printed in the public repository, so neither
    # may ever sign tokens outside explicit dev mode.
    "replace-with-a-long-random-value",
    "REPLACE_ME_generate_a_random_secret_locally_do_not_commit",
}

# Environment variable families this app owns. A variable in one of these
# families that matches no setting is almost certainly a typo that would
# otherwise be silently ignored, dropping a safety bound (M4).
_OWNED_ENV_PREFIXES = (
    "JWT_",
    "CORS_",
    "RATE_",
    "WS_",
    "EVENT_",
    "PRESENCE_",
    "MAX_",
    "ACCESS_TOKEN_",
    "GUEST_TOKEN_",
    "AUTH_",
    "ROOM_",
    "SUBSCRIPTION_",
    "FORWARDED_",
    "REDIS_",
    "DATABASE_",
    "ALLOW_INSECURE_",
    "BCRYPT_",
    "LOGIN_",
    "BODY_",
    "ENABLE_HSTS",
    "ENVIRONMENT",
    "APP_NAME",
)


class Settings(BaseSettings):
    """Runtime configuration. Secrets come from the environment only."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "PointGoblin"
    environment: Literal["dev", "production", "test"] = "production"
    allow_insecure_jwt_secret: bool = False
    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/pointgoblin"
    redis_url: str = "redis://localhost:6379/0"
    redis_timeout_seconds: float = Field(default=2.0, ge=0.1, le=30)
    event_bus: Literal["memory", "redis"] = "redis"
    jwt_secret: str = "change-me-in-production"
    # Kept as a setting only so a misconfigured deployment fails loudly at
    # startup. The algorithm is pinned to HS256 in app.security and this
    # value is never used to sign or verify.
    jwt_algorithm: Literal["HS256"] = "HS256"
    access_token_minutes: int = Field(default=60 * 24, ge=1, le=60 * 24 * 7)
    guest_token_minutes: int = Field(default=60 * 12, ge=1, le=60 * 24 * 7)
    ws_ticket_seconds: int = Field(default=60, ge=10, le=120)
    rate_limit_enabled: bool = True
    auth_rate_limit: int = Field(default=20, ge=1, le=10000)
    login_account_rate_limit: int = Field(default=10, ge=1, le=10000)
    room_rate_limit: int = Field(default=10, ge=1, le=10000)
    room_mutation_rate_limit: int = Field(default=60, ge=1, le=100000)
    join_room_rate_limit: int = Field(default=60, ge=1, le=100000)
    rate_window_seconds: int = Field(default=60, ge=1, le=3600)
    ws_message_rate_limit: int = Field(default=120, ge=1, le=100000)
    ws_connection_rate_limit: int = Field(default=60, ge=1, le=100000)
    ws_max_sockets_per_participant: int = Field(default=3, ge=1, le=10)
    ws_max_message_bytes: int = Field(default=64 * 1024, ge=256, le=256 * 1024)
    # Largest legitimate HTTP payload in this API is a small JSON body
    # (the longest field is a 200 character story title), so 64 KB is a
    # generous cap; anything larger is refused before parsing (PG-S2).
    max_request_body_bytes: int = Field(default=64 * 1024, ge=1024, le=1024 * 1024)
    body_read_timeout_seconds: float = Field(default=30.0, ge=1, le=600)
    subscription_queue_maxsize: int = Field(default=50, ge=1, le=1000)
    ws_send_timeout_seconds: float = Field(default=10, ge=0.1, le=60)
    presence_ttl_seconds: int = Field(default=300, ge=5, le=3600)
    max_stories_per_room: int = Field(default=200, ge=1, le=10000)
    max_participants_per_room: int = Field(default=300, ge=1, le=10000)
    max_rooms_per_user: int = Field(default=100, ge=1, le=100000)
    room_expiry_days: int = Field(default=90, ge=1, le=3650)
    bcrypt_concurrency: int = Field(default=4, ge=1, le=64)
    enable_hsts: bool = False
    # Comma separated list of proxy addresses whose X-Forwarded-For header
    # uvicorn may trust, for example "172.18.0.2". Empty means trust no
    # forwarded headers. "*" is refused outside dev mode (M2): trusting
    # every peer lets a direct caller rotate forwarded IPs and bypass
    # every IP based rate limit. The Docker image passes this through to
    # uvicorn; see backend/Dockerfile.
    forwarded_allow_ips: str = ""
    cors_origins: list[str] = ["http://localhost:5173", "http://localhost:8080"]

    @field_validator("cors_origins")
    @classmethod
    def check_cors_origins(cls, value: list[str]) -> list[str]:
        for origin in value:
            if origin == "*":
                raise ValueError(
                    "CORS_ORIGINS must not contain '*': the API sends "
                    "credentials, so list each allowed origin explicitly."
                )
            parsed = urlparse(origin)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError(f"CORS origin {origin!r} is not an http(s) origin")
        return value

    @model_validator(mode="after")
    def validate_settings(self) -> "Settings":
        dev_mode = self.environment == "dev" or self.allow_insecure_jwt_secret
        if not dev_mode:
            # H1: a short, empty or low variety secret makes every token
            # forgeable, so production refuses to start with one instead
            # of only rejecting the four shipped defaults.
            if self.jwt_secret in KNOWN_DEFAULT_JWT_SECRETS:
                raise ValueError(
                    "JWT_SECRET is set to a known default value. Set JWT_SECRET to a "
                    "strong random secret of at least 32 characters, or set "
                    "ENVIRONMENT=dev (or ALLOW_INSECURE_JWT_SECRET=true) for "
                    "local development only."
                )
            if len(self.jwt_secret) < 32:
                raise ValueError(
                    "JWT_SECRET must be at least 32 characters outside dev mode. "
                    "Generate a long random secret, or set ENVIRONMENT=dev for "
                    "local development only."
                )
            if len(set(self.jwt_secret)) < 10:
                raise ValueError(
                    "JWT_SECRET has too little variety to be a random secret. "
                    "Generate a long random secret instead of a repeated pattern."
                )
            if self.forwarded_allow_ips.strip() == "*":
                raise ValueError(
                    "FORWARDED_ALLOW_IPS must list the proxy addresses to trust, "
                    "not '*', outside dev mode."
                )
        self._warn_unknown_env_vars()
        return self

    def _warn_unknown_env_vars(self) -> None:
        known = {name.upper() for name in type(self).model_fields}
        for key in sorted(os.environ):
            if key in known:
                continue
            if any(key.startswith(prefix) for prefix in _OWNED_ENV_PREFIXES):
                logger.warning(
                    "Ignoring unknown environment variable %s. Check for a typo "
                    "against backend/.env.example.",
                    key,
                )


@lru_cache
def get_settings() -> Settings:
    """Return the cached settings instance."""
    return Settings()
