"""One-time fixes of data saved by older versions (docs/migrations.md). Each runs once per library, at app start, and
is recorded in the Migration table; once every library has run one, it can be deleted from ONCE."""
from __future__ import annotations

import json
from typing import Callable

from sqlmodel import Session, select

from music_organizer.db.models import Migration


def _hints(session: Session) -> int:
    """Hints replaced unlocked manual edits ("guesses"): a field you last edited by hand without locking it becomes a
    hint (hinted_fields is NULL until then)."""
    conn = session.connection()
    todo = conn.exec_driver_sql("SELECT id, locked_fields FROM track WHERE hinted_fields IS NULL").fetchall()
    for track_id, locked in todo:
        locked = set(json.loads(locked) if isinstance(locked, str) else locked or [])
        last: dict[str, str] = {}
        for field, origin in conn.exec_driver_sql(
                "SELECT field, origin FROM changelog WHERE track_id = ? ORDER BY id", (track_id,)):
            last[field] = origin
        hinted = sorted(f for f, o in last.items() if o == "manual" and f not in locked)
        conn.exec_driver_sql("UPDATE track SET hinted_fields = ? WHERE id = ?", (json.dumps(hinted), track_id))
    return len(todo)


def _titles_to_songs(session: Session) -> int:
    from music_organizer.services import aliases  # noqa: PLC0415
    return aliases.titles_to_songs(session)


def _alias_guess(session: Session) -> int:
    from music_organizer.services import aliases  # noqa: PLC0415
    return aliases.mark_guesses(session)


def _aliases(fix: str) -> Callable[[Session], int]:
    def run(session: Session) -> int:
        from music_organizer.services import aliases  # noqa: PLC0415
        return getattr(aliases, fix)(session)
    return run


def _judge_unjudged(session: Session) -> int:
    from music_organizer.services import matching  # noqa: PLC0415
    return matching.judge_unjudged(session)


# name -> the fix (returns how many rows it changed). In the order they run; a name is never reused.
ONCE: dict[str, Callable[[Session], int]] = {
    "hints": _hints,
    "titles_to_songs": _titles_to_songs,
    "alias_guess": _alias_guess,
    "judge_unjudged": _judge_unjudged,
    "series_names": _aliases("clean_series_names"),
    "bad_artist_names": _aliases("forget_bad_artist_names"),
    "series_ties": _aliases("tie_series_groups"),
}


def run(session: Session) -> int:
    """The fixes this library hasn't had yet, each recorded as done. Commits nothing. Returns how many rows changed."""
    done = set(session.exec(select(Migration.name)))
    changed = 0
    for name, fix in ONCE.items():
        if name not in done:
            changed += fix(session)
            session.add(Migration(name=name))
            session.flush()
    return changed
