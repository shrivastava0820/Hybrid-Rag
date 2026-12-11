"""Database setup and ORM models (SQLAlchemy 2).

Tables (schema owned by Alembic, see migrations/):
- api_keys:   hashed API keys bound to an owner_id and scopes
- documents:  one row per (owner_id, filename) ingested PDF
- chunks:     the chunk source of truth (text + metadata) that both the
              BM25 index and Qdrant are built from
- chat_logs:  one row per /ask or /ask/stream request

Production uses Postgres (DATABASE_URL=postgresql+psycopg://...); SQLite
works for local dev and tests.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
    sessionmaker,
)

import config

REPO_ROOT = Path(__file__).resolve().parent.parent
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
MIGRATIONS_DIR = REPO_ROOT / "migrations"


def _utcnow() -> datetime:
    return datetime.now(UTC)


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
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class Document(Base):
    """An ingested PDF. Re-ingesting the same filename for an owner replaces it."""

    __tablename__ = "documents"
    __table_args__ = (UniqueConstraint("owner_id", "filename", name="uq_documents_owner_filename"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pages: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    chunks: Mapped[list["Chunk"]] = relationship(
        back_populates="document", cascade="all, delete-orphan", passive_deletes=True
    )


class Chunk(Base):
    """A retrievable text chunk. chunk_id is the join key shared with Qdrant and BM25."""

    __tablename__ = "chunks"

    chunk_id: Mapped[str] = mapped_column(String(768), primary_key=True)
    document_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), index=True, nullable=False
    )
    owner_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    source: Mapped[str] = mapped_column(String(512), nullable=False)
    page_number: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    document: Mapped[Document] = relationship(back_populates="chunks")


class ChatLog(Base):
    """One question/answer exchange (including failed ones) for history and audit."""

    __tablename__ = "chat_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    api_key_id: Mapped[int | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL"), index=True, nullable=True
    )
    owner_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    top_k: Mapped[int] = mapped_column(Integer, nullable=False)
    source_chunk_ids: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    streamed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), index=True, nullable=False, default=_utcnow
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
        if _engine is not None:
            _engine.dispose()
        _ensure_sqlite_dir(target_url)
        kwargs: dict[str, Any] = {"future": True}
        if target_url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False}
        else:
            kwargs["pool_pre_ping"] = True
        _engine = create_engine(target_url, **kwargs)
        _SessionLocal = sessionmaker(bind=_engine, autoflush=False, autocommit=False, expire_on_commit=False)
        _configured_url = target_url
    return _engine


def get_session_factory(database_url: str | None = None) -> sessionmaker:
    get_engine(database_url)
    assert _SessionLocal is not None
    return _SessionLocal


def run_migrations(database_url: str | None = None, revision: str = "head") -> None:
    """Apply Alembic migrations (the only way tables are created)."""
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.attributes["database_url"] = database_url or config.DATABASE_URL
    get_engine(database_url)  # also creates the SQLite parent dir if needed
    command.upgrade(cfg, revision)


def init_db(database_url: str | None = None) -> None:
    """Bring the database schema up to date (Alembic upgrade head)."""
    run_migrations(database_url)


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
