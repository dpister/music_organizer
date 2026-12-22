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
        added = _add_missing_columns(engine)
        _drop_removed_columns(engine)
        if ("track", "db_edited") in added:
            # "Recheck changed songs" now means: edited by you since the last check. Once: songs waiting for a
            # check that carry a hint or a lock.
            with engine.begin() as conn:
                conn.exec_driver_sql("UPDATE track SET db_edited = 1 WHERE db_dirty = 1 AND ("
                                     "COALESCE(hinted_fields, '[]') != '[]' OR COALESCE(locked_fields, '[]') != '[]')")
        _migrate_hints(engine)
        if ("source", "sound_note") in added:
            # Why a sound comparison failed was kept in unavailable_reason: it gets its own column, once.
            with engine.begin() as conn:
                conn.exec_driver_sql("UPDATE source SET sound_note = unavailable_reason, unavailable_reason = '' "
                                     "WHERE unavailable_reason LIKE 'couldn''t compare the sound%'")
        if ("changelog", "action_id") in added:
            # The History is kept by action now: each entry from before becomes one (services/history.py).
            from music_organizer.services import history  # noqa: PLC0415
            with Session(engine) as s:
                history.migrate_legacy(s)
                s.commit()
        _engine = engine
        rows.changes.touch_all()  # another library, or the same one opened again: every row may differ
    return _engine


def _migrate_hints(engine: Engine) -> None:
    """Hints (💡) replaced unlocked manual edits ("guesses"): a field you last edited by hand without locking it
    becomes a hint, once (hinted_fields is NULL until then)."""
    import json  # noqa: PLC0415
    with engine.begin() as conn:
        todo = conn.exec_driver_sql("SELECT id, locked_fields FROM track WHERE hinted_fields IS NULL").fetchall()
        for track_id, locked in todo:
            locked = set(json.loads(locked) if isinstance(locked, str) else locked or [])
            last: dict[str, str] = {}
            for field, origin in conn.exec_driver_sql(
                    "SELECT field, origin FROM changelog WHERE track_id = ? ORDER BY id", (track_id,)):
                last[field] = origin
            hinted = sorted(f for f, o in last.items() if o == "manual" and f not in locked)
            conn.exec_driver_sql("UPDATE track SET hinted_fields = ? WHERE id = ?", (json.dumps(hinted), track_id))


# Columns that were removed from the model. Kept here so older databases lose them (an insert would fail on a NOT NULL
# column the model no longer fills).
REMOVED = (("track", "needs_review"), ("track", "locked"))


def _drop_removed_columns(engine: Engine) -> None:
    import json  # noqa: PLC0415
    from music_organizer.db.models import EDITABLE_FIELDS  # noqa: PLC0415
    insp = inspect(engine)
    with engine.begin() as conn:
        for table, column in REMOVED:
            if column not in {c["name"] for c in insp.get_columns(table)}:
                continue
            if (table, column) == ("track", "locked"):  # the whole-track lock: every field locked instead
                conn.exec_driver_sql("UPDATE track SET locked_fields = ? WHERE locked = 1",
                                     (json.dumps(list(EDITABLE_FIELDS)),))
            conn.exec_driver_sql(f'ALTER TABLE "{table}" DROP COLUMN "{column}"')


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
