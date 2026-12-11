"""Alembic environment.

The database URL comes from (in order): a URL passed programmatically by
db.run_migrations(), else the DATABASE_URL env var via src/config.py. It is
never read from alembic.ini, so credentials stay out of git.

CLI usage (from the repo root):  alembic upgrade head
"""

from logging.config import fileConfig
from pathlib import Path
import sys

from alembic import context
from sqlalchemy import create_engine, pool

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import config as app_config  # noqa: E402
import db  # noqa: E402

alembic_config = context.config
if alembic_config.config_file_name is not None and not alembic_config.attributes.get("database_url"):
    # Only configure logging for CLI runs; programmatic runs keep the app's logging.
    fileConfig(alembic_config.config_file_name, disable_existing_loggers=False)

target_metadata = db.Base.metadata


def _database_url() -> str:
    return alembic_config.attributes.get("database_url") or app_config.DATABASE_URL


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = create_engine(_database_url(), poolclass=pool.NullPool, future=True)
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=connection.dialect.name == "sqlite",
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
