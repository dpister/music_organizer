"""The daily clean-up: what LibSync keeps on this computer only for a while is deleted on time (docs/data-locations.md, The
daily clean-up). Once a day as a quiet job, some minutes after the app start at the earliest (app.watch_cleanup)."""
from __future__ import annotations

import logging
import shutil
import time
from datetime import date, timedelta
from pathlib import Path

from sqlmodel import Session, select

from music_organizer.config import local_dir
from music_organizer.db.models import Job, Source, Track, utcnow
from music_organizer.db.session import get_engine
from music_organizer.metadata import covers
from music_organizer.services import history, jobs, rows, videos
from music_organizer.services.library import preferred_source

log = logging.getLogger("libsync")

STAMP = "cleaned-up.txt"  # in local_dir(): the day of the last one
DAY = 86400
SUGGESTION_DAYS = 7       # a suggestion for a song whose video works
LEFT_OVER = ("cache.db", "cookies-in-use.txt")  # of older versions: nothing reads them


def due() -> bool:
    try:
        return (local_dir() / STAMP).read_text(encoding="utf-8").strip() != date.today().isoformat()
    except OSError:
        return True


def run(ctx: jobs.JobContext) -> str:
    """The job. One part that fails doesn't stop the others."""
    done = []
    for what, part in (("suggestions", old_suggestions), ("previews", old_previews), ("thumbnails", old_thumbnails),
                       ("unfinished downloads and imports", unfinished), ("files for Undo", history.prune_kept),
                       ("left over files", left_over)):
        jobs.check_stop()
        try:
            if n := part():
                done.append(f"{n} {what}")
        except Exception:  # noqa: BLE001 - tried again tomorrow
            log.warning("Clean-up: %s", what, exc_info=True)
    (local_dir() / STAMP).write_text(date.today().isoformat(), encoding="utf-8")
    message = f"Deleted: {', '.join(done)}." if done else "Nothing to delete."
    log.info("Daily clean-up. %s", message)
    return message


def _wants_video(session: Session, track: Track | None) -> bool:
    """Its video is gone or 18+ (or it has none), and you didn't say that the audio file is enough."""
    if track is None or track.local_only:
        return False
    src = preferred_source(session, track)
    return src is None or not videos.usable(src)


def old_suggestions() -> int:
    """Those of songs whose video works, after SUGGESTION_DAYS. Not the links you added."""
    limit, n = utcnow() - timedelta(days=SUGGESTION_DAYS), 0
    old = (Source.suggested == True, Source.rejected == False, Source.origin == "search", Source.created_at < limit)  # noqa: E712
    with Session(get_engine()) as s:
        songs = list(s.exec(select(Source.track_id).where(*old).distinct()))
    for track_id in songs:
        if jobs.pending_for(track_id):  # a job has it: tomorrow
            continue
        with jobs.track_scope("storage", track_id, None), Session(get_engine()) as s:
            track = s.get(Track, track_id)
            if track is None or _wants_video(s, track):
                continue
            for src in s.exec(select(Source).where(Source.track_id == track_id, *old)).all():
                if src.id != track.preferred_source_id:
                    s.delete(src)
                    n += 1
            s.commit()
        rows.changes.touch([track_id])
    return n


def old_previews() -> int:
    """After a day without use, unless the song still waits for another video; a suggestion's go with it."""
    folder = videos.preview_dir()
    if not folder.is_dir():
        return 0
    with Session(get_engine()) as s:
        def wanted(video_id: str) -> bool:
            src = s.exec(select(Source).where(Source.platform == "youtube", Source.external_id == video_id)).first()
            if src is None or src.rejected:
                return False
            return src.suggested or _wants_video(s, s.get(Track, src.track_id))
        old = [p for p in folder.iterdir() if p.is_file() and _age(p) > DAY and not wanted(p.stem)]
    return sum(map(_delete, old))


def old_thumbnails() -> int:
    with Session(get_engine()) as s:
        suggested = s.exec(select(Source).where(Source.suggested == True, Source.rejected == False)).all()  # noqa: E712
        return covers.forget_thumbnails([covers.source_thumbnails(src) for src in suggested])


def unfinished() -> int:
    """What a download or an import left behind that LibSync didn't finish. Picked files wait here for their import."""
    staging = local_dir() / "staging"
    if not staging.is_dir():
        return 0
    with Session(get_engine()) as s:
        importing = s.exec(select(Job.id).where(Job.kind == "import", Job.status.in_(("queued", "running")))).first()
    folders = [p for p in staging.iterdir() if p.is_dir() and p.name not in ("previews", "import")]
    if not importing and (staging / "import").is_dir():
        folders += [p for p in (staging / "import").iterdir() if p.is_dir()]
    return sum(_delete(p) for p in folders if _age(p) > DAY)


def left_over() -> int:
    return sum(_delete(p) for name in LEFT_OVER if (p := local_dir() / name).is_file() and _age(p) > DAY)


def _age(path: Path) -> float:
    """Seconds since it, or anything in it, was changed."""
    newest = path.stat().st_mtime
    if path.is_dir():
        newest = max([newest, *(p.stat().st_mtime for p in path.rglob("*"))])
    return time.time() - newest


def _delete(path: Path) -> int:
    try:
        shutil.rmtree(path) if path.is_dir() else path.unlink()
        return 1
    except OSError:  # open just now: tomorrow
        return 0
