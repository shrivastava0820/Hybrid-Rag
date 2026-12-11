"""Database setup and ORM models for API-key authentication."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from sqlalchemy import Boolean, DateTime, Integer, String, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

import config


class Base(DeclarativeBase):
    """Base class for SQLAlchemy ORM models."""


class ApiKey(Base):
    """Hashed API key record bound to an owner_id and permission scopes."""

    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    scopes: Mapped[str] = mapped_column(String(256), nullable=False, default="ingest,ask")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    rate_limit_per_minute: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )


_engine = None
_SessionLocal = None
_configured_url: str | None = None


def _ensure_sqlite_dir(database_url: str) -> None:
    if database_url.startswith("sqlite:///") and not database_url.endswith(":memory:"):
        db_path = Path(database_url.removeprefix("sqlite:///"))
        db_path.parent.mkdir(parents=True, exist_ok=True)


def get_engine(database_url: str | None = None):
    """Return (and cache) the SQLAlchemy engine for the active DATABASE_URL."""
    global _engine, _SessionLocal, _configured_url
    target_url = database_url or config.DATABASE_URL
    if _engine is None or _configured_url != target_url:
        _ensure_sqlite_dir(target_url)
        connect_args = {"check_same_thread": False} if target_url.startswith("sqlite") else {}
        _engine = create_engine(target_url, connect_args=connect_args, future=True)
        _SessionLocal = sessionmaker(bind=_engine, autoflush=False, autocommit=False)
        _configured_url = target_url
        Base.metadata.create_all(bind=_engine)
    return _engine


def get_session_factory(database_url: str | None = None) -> sessionmaker:
    get_engine(database_url)
    assert _SessionLocal is not None
    return _SessionLocal


def init_db(database_url: str | None = None) -> None:
    """Create database tables if they do not exist."""
    engine = get_engine(database_url)
    Base.metadata.create_all(bind=engine)


def reset_db_cache() -> None:
    """Dispose cached engine/sessionmaker (intended for test isolation)."""
    global _engine, _SessionLocal, _configured_url
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionLocal = None
    _configured_url = None


def get_db() -> Iterator[Session]:
    """FastAPI dependency yielding a scoped SQLAlchemy session."""
    session_factory = get_session_factory()
    db = session_factory()
    try:
        yield db
    finally:
        db.close()

