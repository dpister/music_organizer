"""Did the daily update of yt-dlp work? The launcher (update_ytdlp) notes it, the Library page says so after a few days:
without updates downloads stop working sooner or later, as YouTube changes."""
from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path

from music_organizer.config import local_dir, write_json

log = logging.getLogger("libsync")

DAYS = 3  # days with a start of LibSync on which it failed, before the banner comes (once means little: no connection)


def _path() -> Path:
    return local_dir() / "yt-dlp-failed.json"


def _days() -> list[str]:
    try:
        days = json.loads(_path().read_text(encoding="utf-8"))["days"]
        return [str(d) for d in days] if isinstance(days, list) else []
    except (OSError, ValueError, KeyError, TypeError):
        return []


def worked() -> None:
    _path().unlink(missing_ok=True)


def failed() -> None:
    today = date.today().isoformat()
    if today not in (days := _days()):
        write_json(_path(), {"days": [*days, today][-30:]})


def banner() -> bool:
    """It failed on DAYS days, and didn't work since."""
    return len(_days()) >= DAYS
