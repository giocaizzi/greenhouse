"""Database engine, session, and Alembic-backed schema initialisation."""

from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL, Engine
from sqlalchemy.orm import Session, sessionmaker

from greenhouse_core.constants import SQLITE_BUSY_TIMEOUT_MS


def create_db_engine(db_url: str) -> Engine:
    """Create a SQLAlchemy engine from a database URL.

    A SQLite *file* gets WAL, a busy timeout and ``synchronous=NORMAL`` on every connection:
    the server's request threads, scheduler jobs and pump watcher each hold their own
    connection, and without them a reader waits on a writer and a second writer fails with
    "database is locked". In-memory databases keep SQLite's defaults.
    """
    engine = create_engine(db_url)
    if _is_sqlite_file(engine.url):
        event.listen(engine, "connect", _tune_sqlite_file)
    return engine


def _is_sqlite_file(url: URL) -> bool:
    """True for a SQLite URL naming a file, not ``:memory:`` or a ``mode=memory`` URI."""
    if url.get_backend_name() != "sqlite":
        return False
    return url.database not in {None, "", ":memory:"} and url.query.get("mode") != "memory"


def _tune_sqlite_file(dbapi_connection: Any, _record: object) -> None:  # noqa: ANN401 — the DBAPI connection is untyped
    """Set the per-connection pragmas (``journal_mode=WAL`` persists in the file, the rest do not)."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        cursor.execute("PRAGMA journal_mode = WAL")
        cursor.execute("PRAGMA synchronous = NORMAL")
    finally:
        cursor.close()


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a session factory bound to an engine."""
    return sessionmaker(bind=engine)


def init_db(engine: Engine) -> None:
    """Bring the database schema up to Alembic head (``alembic upgrade head``).

    An empty database runs the whole chain from baseline; an Alembic-managed one
    applies its pending revisions (a no-op at head). A database created before
    Alembic (tables but no ``alembic_version``) is no longer repaired here: check
    its schema against head and ``alembic stamp head`` it by hand first.
    """
    cfg = _alembic_config(engine)
    with engine.connect() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")
        conn.commit()


def _alembic_config(engine: Engine) -> Config:
    """Build an in-memory Alembic Config bound to the given engine URL.

    ``configure_logging=False`` tells ``migrations/env.py`` not to run ``fileConfig``:
    in-process migrations must leave the host's logging setup alone.
    """
    here = Path(__file__).resolve().parent
    cfg_path = here / "alembic.ini"
    cfg = Config(str(cfg_path))
    cfg.set_main_option("script_location", str(here / "migrations"))
    cfg.set_main_option("sqlalchemy.url", str(engine.url))
    cfg.attributes["configure_logging"] = False
    return cfg


def head_revision() -> str | None:
    """Return the current head revision id (used by tests / diagnostics)."""
    here = Path(__file__).resolve().parent
    script = ScriptDirectory(str(here / "migrations"))
    return script.get_current_head()
