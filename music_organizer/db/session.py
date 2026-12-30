from __future__ import annotations

import threading
from collections.abc import Iterator

from sqlalchemy import event, inspect
from sqlalchemy.engine import Engine
from sqlmodel import Session, SQLModel, create_engine

from music_organizer.config import get_data_dir, prepare_data_dir
from music_organizer.db import models  # noqa: F401  (register tables)
from music_organizer.services import replay  # noqa: F401  (knows when a thread holds the write lock)
from music_organizer.services import rows  # (which songs changed: the library page's poll)

_engine: Engine | None = None
_engine_lock = threading.RLock()


def get_engine() -> Engine:
    global _engine
    if _engine is not None:
        return _engine
    with _engine_lock:  # web requests and the background worker may both get here first
        return _create_engine()


def _create_engine() -> Engine:
    """Only a finished engine is published in `_engine`: another thread (the job worker) must never get one
    whose tables don't exist yet."""
    global _engine
    if _engine is None:
        data = get_data_dir()
        prepare_data_dir(data)
        engine = create_engine(
            f"sqlite:///{(data / 'library.db').as_posix()}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )

        @event.listens_for(engine, "connect")
        def _pragmas(dbapi_conn, _record):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        SQLModel.metadata.create_all(engine)
        _add_missing_columns(engine)
        _engine = engine
        rows.changes.touch_all()  # another library, or the same one opened again: every row may differ
    return _engine


def _add_missing_columns(engine: Engine) -> set[tuple[str, str]]:
    """Tiny auto-migration: new model fields become new columns in an existing database."""
    insp = inspect(engine)
    added: set[tuple[str, str]] = set()
    with engine.begin() as conn:
        for table in SQLModel.metadata.sorted_tables:
            existing = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in existing:
                    continue
                ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {col.type.compile(engine.dialect)}'
                default = col.default.arg if col.default is not None and not callable(col.default.arg) else None
                if isinstance(default, bool):
                    ddl += f" DEFAULT {int(default)}"
                elif isinstance(default, (int, float)):
                    ddl += f" DEFAULT {default}"
                elif isinstance(default, str):
                    ddl += " DEFAULT '" + default.replace("'", "''") + "'"
                conn.exec_driver_sql(ddl)
                added.add((table.name, col.name))
        if ("track", "data_open") in added and ("track", "user_approved") not in added:
            # "Approve without DB Entry" approved the names too, "Approve DB" doesn't: those songs keep both
            conn.exec_driver_sql("UPDATE track SET data_approved = 1 WHERE user_approved = 1")
    return added


def reset_engine() -> None:
    """Drop the cached engine (tests switch data dirs)."""
    global _engine
    with _engine_lock:
        if _engine is not None:
            _engine.dispose()
        _engine = None


def get_session() -> Iterator[Session]:
    with Session(get_engine()) as session:
        yield session
