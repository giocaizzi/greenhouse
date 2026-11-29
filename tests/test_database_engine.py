"""``create_db_engine`` tunes a file SQLite database for one server with many threads.

The scheduler jobs, the threadpool request handlers and the pump watcher each open their own
connection to the same file. In WAL mode readers no longer wait on a writer, and the busy
timeout makes a second writer wait for the lock instead of failing with "database is locked".
In-memory databases (the tests' default) are left exactly as they were.
"""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import make_url, text

from greenhouse_core.constants import SQLITE_BUSY_TIMEOUT_MS
from greenhouse_core.database import _is_sqlite_file, create_db_engine

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.engine import Connection, Engine

LOCK_HOLD_SECONDS = 0.3
SYNCHRONOUS_NORMAL = 1  # PRAGMA synchronous reports NORMAL as 1
SYNCHRONOUS_FULL = 2  # SQLite's default
FOREIGN_KEYS_OFF = 0  # unchanged: the schema does not rely on enforced foreign keys


def _pragma(conn: Connection, name: str) -> object:
    return conn.execute(text(f"PRAGMA {name}")).scalar_one()


@pytest.fixture
def file_engine(tmp_path: Path) -> Engine:
    """An engine over a fresh SQLite file with one table."""
    engine = create_db_engine(f"sqlite:///{tmp_path / 'greenhouse.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE t (v INTEGER)"))
    return engine


def test_a_file_database_gets_wal_busy_timeout_and_normal_sync(file_engine: Engine) -> None:
    """Every pooled connection to a file runs WAL, the named busy timeout and synchronous=NORMAL."""
    with file_engine.connect() as conn:
        assert _pragma(conn, "journal_mode") == "wal"
        assert _pragma(conn, "busy_timeout") == SQLITE_BUSY_TIMEOUT_MS
        assert _pragma(conn, "synchronous") == SYNCHRONOUS_NORMAL
        assert _pragma(conn, "foreign_keys") == FOREIGN_KEYS_OFF


_SHARED_CACHE_URL = pytest.param(
    "sqlite:///file:shared?mode=memory&cache=shared&uri=true",
    marks=pytest.mark.filterwarnings("ignore:Selection of the SingletonThreadPool"),  # SQLAlchemy's pool pick
    id="shared-cache",
)


@pytest.mark.parametrize("url", ["sqlite://", "sqlite:///:memory:", _SHARED_CACHE_URL])
def test_an_in_memory_database_is_left_alone(url: str) -> None:
    """In-memory databases (plain and shared-cache) keep SQLite's defaults."""
    with create_db_engine(url).connect() as conn:
        assert _pragma(conn, "journal_mode") == "memory"
        assert _pragma(conn, "synchronous") == SYNCHRONOUS_FULL


def test_a_non_sqlite_url_is_not_a_sqlite_file() -> None:
    """Only a SQLite URL can be a SQLite file: other backends never get the SQLite pragmas."""
    assert _is_sqlite_file(make_url("postgresql://user@host/db")) is False


def _hold_the_write_lock(engine: Engine, holding: threading.Event, release: threading.Event) -> None:
    """Open a write transaction, signal ``holding``, and commit ``LOCK_HOLD_SECONDS`` after ``release``."""
    with engine.connect() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        conn.execute(text("INSERT INTO t VALUES (1)"))
        holding.set()
        release.wait(timeout=5)
        time.sleep(LOCK_HOLD_SECONDS)
        conn.exec_driver_sql("COMMIT")


def test_a_second_writer_waits_for_the_lock_instead_of_failing(file_engine: Engine) -> None:
    """A writer that finds the file locked waits for the holder to commit, then writes."""
    holding, release = threading.Event(), threading.Event()
    holder = threading.Thread(target=_hold_the_write_lock, args=(file_engine, holding, release))
    holder.start()
    assert holding.wait(timeout=5)
    with file_engine.connect() as reader:  # WAL: a reader is not blocked by the open write
        assert reader.execute(text("SELECT count(*) FROM t")).scalar_one() == 0
    release.set()
    started = time.monotonic()
    with file_engine.begin() as conn:
        conn.execute(text("INSERT INTO t VALUES (2)"))
    waited = time.monotonic() - started
    holder.join(timeout=5)

    assert waited >= LOCK_HOLD_SECONDS / 2
    with file_engine.connect() as conn:
        assert conn.execute(text("SELECT v FROM t ORDER BY v")).scalars().all() == [1, 2]
