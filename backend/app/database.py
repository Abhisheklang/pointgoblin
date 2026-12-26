"""Database engine and session management."""

import logging
from collections.abc import Generator

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

if settings.database_url.startswith("sqlite"):
    engine = create_engine(
        settings.database_url, connect_args={"check_same_thread": False}, pool_pre_ping=True
    )

    @event.listens_for(engine, "connect")
    def _sqlite_parity(dbapi_connection, _record) -> None:
        # Match Postgres semantics locally (M13): foreign keys enforced,
        # writers wait instead of failing instantly on a locked database,
        # and WAL keeps readers from blocking the one writer.
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

else:
    engine = create_engine(
        settings.database_url,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=20,
        pool_timeout=10,
        pool_recycle=1800,
    )
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    """Yield a database session and close it when the request ends."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """Create tables. Used for local runs and tests.

    This creates missing tables, including the participant and revocation
    tables added in 1.0.1, but it never alters an existing table. Column
    changes on a live database still need a real migration; there is no
    migration tool in this project yet, which the lane report flags.
    """
    from app import models  # noqa: F401

    if engine.dialect.name == "postgresql":
        # Two API replicas boot together in the Compose stack. Without a
        # lock both run CREATE TABLE at once and one crashes on the race.
        # A session advisory lock serialises schema creation; the second
        # replica then sees every table already present.
        with engine.connect() as connection:
            connection.execute(text("SELECT pg_advisory_lock(727271)"))
            try:
                models.Base.metadata.create_all(bind=connection)
                connection.commit()
            finally:
                connection.execute(text("SELECT pg_advisory_unlock(727271)"))
                connection.commit()
    else:
        models.Base.metadata.create_all(bind=engine)


def database_healthy() -> bool:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except Exception:
        logger.warning("Database health check failed", exc_info=True)
        return False
