"""What LibSync keeps in this computer's folder, how big it is, and what you may clear (Settings, This computer, Storage:
docs/data-locations.md#storage). The launcher uses clear_window_cache too: what needs the database is imported where it is needed."""
from __future__ import annotations

import logging
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from music_organizer.config import local_dir

log = logging.getLogger("libsync")

CLEAR_WINDOW = "clear-window-cache.txt"  # in local_dir(): the launcher empties the cache before it opens the window
_BROWSER = Path("webview", "EBWebView", "Default")
WINDOW_CACHE = ("Cache", "Code Cache", "GPUCache")  # never Local Storage (what the pages remember) or the rest


@dataclass
class Line:
    key: str
    name: str
    about: str
    size: int = 0
    clears: int = 0      # bytes of it "Clear" deletes
    why_not: str = ""    # why nothing can be cleared now
    fixed: bool = False  # no Clear at all
    ask: str = ""        # the confirmation: what clearing costs


def size_text(n: int) -> str:
    if n < 50_000:
        return "0 MB" if n == 0 else "under 0.1 MB"
    mb = n / 1e6
    return f"{mb / 1000:.1f} GB" if mb >= 1000 else f"{mb:.0f} MB" if mb >= 10 else f"{mb:.1f} MB"


def _size(path: Path) -> int:
    """A file's or a folder's. Something may be deleted meanwhile."""
    try:
        if not path.is_dir():
            return path.stat().st_size
    except OSError:
        return 0
    total = 0
    for folder, _dirs, names in os.walk(path):
        for name in names:
            try:
                total += os.stat(os.path.join(folder, name)).st_size
            except OSError:
                pass
    return total


def lines() -> tuple[list[Line], int]:
    """(the lines of Settings, all of this computer's folder)."""
    from music_organizer.metadata import answers  # noqa: PLC0415
    from music_organizer.services import history, videos  # noqa: PLC0415
    root = local_dir()
    window = Line("window", "Window's browser data", "What LibSync's window saves to open pages faster, and the browser's own files.",
                  _size(root / "webview"), sum(_size(root / _BROWSER / name) for name in WINDOW_CACHE),
                  ask="Cleared the next time LibSync starts, as its window uses it now. What the pages remember stays.")
    if (root / CLEAR_WINDOW).is_file():
        window.why_not = "Will be cleared the next time LibSync starts"
    undo_files = _size(history.kept_dir("files"))
    undo = Line("undo", "Kept for Undo", f"Covers and audio files an action replaced, for {history.KEEP_DAYS} days.",
                _size(history.kept_dir("covers")) + undo_files, sum(_size(p) for p in _covers_to_load()),
                why_not="What is left can't be downloaded again, so it stays until its 30 days are over",
                ask="Only automatic covers: an Undo loads them again from the internet, if they are still there. Your own covers and the audio files stay.")
    previews = Line("previews", "Previews", "The sound of suggested videos, to listen to and compare.",
                    _size(videos.preview_dir()), sum(_size(p) for p in _free_previews()),
                    why_not="A job uses them now", ask="They are downloaded again when you need them.")
    kept = Line("answers", "Kept answers", f"What the databases answered, for up to {answers.ENTRY_AGE // answers.DAY} days.",
                sum(_size(p) for p in answers.path().parent.glob(answers.path().name + "*")),
                ask="Every search asks the databases again, which is slower and uses up more of their daily limits.")
    kept.clears = kept.size if answers.size()[0] else 0
    logs = Line("logs", "Logs", "What LibSync did, to look into problems.", _size(root / "logs"),
                ask="Earlier problems can't be looked into any more.")
    logs.clears = logs.size
    programs = Line("programs", "Programs", "ffmpeg, fpcalc and Deno, if LibSync downloaded them. It needs them.", _size(root / "tools"), fixed=True)
    out = [window, programs, previews, undo, kept, logs]
    total = _size(root)
    rest = max(0, total - sum(x.size for x in out))
    out.append(Line("rest", "Everything else", "These settings, thumbnails, unfinished downloads.", rest, fixed=True))
    return out, total


def clear(key: str) -> str:
    """Returns what to say."""
    if key == "window":
        (local_dir() / CLEAR_WINDOW).write_text("", encoding="utf-8")
        return "The window's cache is cleared the next time LibSync starts."
    what = {"undo": _clear_covers, "previews": _clear_previews, "answers": _clear_answers, "logs": _clear_logs}[key]
    before = _size(local_dir())
    what()
    freed = max(0, before - _size(local_dir()))
    log.info("Cleared %s: %s", key, size_text(freed))
    return f"Cleared {size_text(freed)}."


# ---------------- Undo ----------------

def _covers_to_load() -> list[Path]:
    return [path for path, _origin, _rows in _automatic_covers()]


def _automatic_covers() -> list[tuple[Path, str, list[int]]]:
    """The kept covers an Undo can load again: (the file, where it came from, the History rows with it as the cover from before).
    Not those of a song a job has, nor what this library's History doesn't know (another library's)."""
    from sqlmodel import Session, select  # noqa: PLC0415

    from music_organizer.db.models import ChangeLog  # noqa: PLC0415
    from music_organizer.db.session import get_engine  # noqa: PLC0415
    from music_organizer.metadata.covers import origin_of  # noqa: PLC0415
    from music_organizer.services import history, jobs  # noqa: PLC0415
    folder = history.kept_dir("covers")
    if not folder.is_dir():
        return []
    before: dict[str, list[int]] = {}
    known, busy = set(), set()
    with Session(get_engine()) as s:
        for row_id, track_id, old, new in s.exec(select(ChangeLog.id, ChangeLog.track_id, ChangeLog.old_data, ChangeLog.new_data)
                                                 .where(ChangeLog.kind == "cover")):
            hashes = {(old or {}).get("hash"), (new or {}).get("hash")} - {None, ""}
            known |= hashes
            if jobs.pending_for(track_id):
                busy |= hashes
            if (old or {}).get("hash"):
                before.setdefault(old["hash"], []).append(row_id)
    out = []
    for path in folder.glob("*.jpg"):
        if path.stem in known - busy and (origin := origin_of(path.read_bytes())).partition(" ")[2]:
            out.append((path, origin, before.get(path.stem, [])))
    return out


def _clear_covers() -> None:
    """First the History learns where each came from (entries from before 2027-01-01 don't say), then the files go."""
    from sqlmodel import Session  # noqa: PLC0415

    from music_organizer.db.models import ChangeLog  # noqa: PLC0415
    from music_organizer.db.session import get_engine  # noqa: PLC0415
    covers = _automatic_covers()
    with Session(get_engine()) as s:
        for _path, origin, rows in covers:
            for row in filter(None, (s.get(ChangeLog, i) for i in rows)):
                if not row.old_data.get("origin"):
                    row.old_data = {**row.old_data, "origin": origin}
                    s.add(row)
        s.commit()
    _delete([path for path, _origin, _rows in covers])


# ---------------- the rest ----------------

def _free_previews() -> list[Path]:
    """Not those of a song a job has."""
    from sqlmodel import Session, select  # noqa: PLC0415

    from music_organizer.db.models import Source  # noqa: PLC0415
    from music_organizer.db.session import get_engine  # noqa: PLC0415
    from music_organizer.services import jobs, videos  # noqa: PLC0415
    folder = videos.preview_dir()
    files = [p for p in folder.iterdir() if p.is_file()] if folder.is_dir() else []
    with Session(get_engine()) as s:
        songs = dict(s.exec(select(Source.external_id, Source.track_id).where(Source.external_id.in_({p.name.split(".")[0] for p in files}))).all())
    return [p for p in files if (song := songs.get(p.name.split(".")[0])) is None or not jobs.pending_for(song)]


def _clear_previews() -> None:
    _delete(_free_previews())


def _clear_answers() -> None:
    from music_organizer.metadata import answers  # noqa: PLC0415
    answers.clear()


def _clear_logs() -> None:
    """The older files go; those in use (LibSync's, the launcher's) are emptied."""
    for p in (local_dir() / "logs").glob("*.log*"):
        try:
            if re.search(r"\.log\.\d+$", p.name):
                p.unlink()
            else:
                os.truncate(p, 0)
        except OSError:
            log.warning("%s could not be cleared", p.name)


def _delete(paths: list[Path]) -> None:
    for p in paths:
        try:
            p.unlink(missing_ok=True)
        except OSError:  # open just now (it is being played)
            pass


def clear_window_cache() -> None:
    """The launcher, before it opens the window: you asked for it in Settings. Still in use: at the next start."""
    asked = local_dir() / CLEAR_WINDOW
    if not asked.is_file():
        return
    folders = [local_dir() / _BROWSER / name for name in WINDOW_CACHE]
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)
    if not any(folder.exists() for folder in folders):
        asked.unlink(missing_ok=True)
