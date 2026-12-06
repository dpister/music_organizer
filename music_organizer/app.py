"""Music Organizer web UI. Run:  .venv\\Scripts\\python -m music_organizer"""
from __future__ import annotations

import subprocess
import sys
from contextlib import asynccontextmanager
from dataclasses import asdict, fields
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

import yt_dlp
from fastapi import Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import or_
from sqlmodel import Session, select

from music_organizer.config import AUDIO_FORMATS, Config, get_data_dir, load_config, save_config
from music_organizer.db.models import EDITABLE_FIELDS, Alias, AudioFile, Job, Playlist, PlaylistEntry, Source, Track
from music_organizer.db.session import get_engine, get_session
from music_organizer.export.playlists import export_all
from music_organizer.importers.youtube_playlist import import_playlist, snapshot_source
from music_organizer.metadata.covers import normalize_cover, save_cover
from music_organizer.metadata import http
from music_organizer.metadata.artists import finalize, split_artists
from music_organizer.metadata.tagger import render_relative_path
from music_organizer.metadata.title_parser import VARIANT_LABELS, VARIANTS
from music_organizer.services import jobs
from music_organizer.services.edits import EditError, history, set_field, set_lock, undo_change
from music_organizer.services.library import (
    PlaylistError, add_to_playlist, audio_file_for, create_playlist, delete_playlist, file_exists,
    move_in_playlist, playlist_names_for, playlist_tracks, preferred_source, remove_from_playlist,
    rename_playlist, sync_track_file,
)
from music_organizer.services.matching import (
    approve, check_track, judge_unjudged, mark_not_found, redetect_cover, remove_cover, unapprove, use_thumbnail,
)
from music_organizer.services import aliases as alias_service
from music_organizer.services.naming import (
    apply_playlist_category, last_log_id, log_net_changes, redetect_track, reset_field, restore, start_from_video,
    tidy_series_aliases,
)
from music_organizer.sources.download import download_track
from music_organizer.sources.ytdlp import base_opts, ffmpeg_available

HERE = Path(__file__).parent
SessionDep = Annotated[Session, Depends(get_session)]


@asynccontextmanager
async def lifespan(_app: FastAPI):
    get_engine()
    jobs.mark_interrupted_jobs()
    with Session(get_engine()) as s:
        if tidy_series_aliases(s) | judge_unjudged(s):
            s.commit()
        todo = artist_cleanup_needed(s)
    if todo:
        jobs.submit_tracks("cleanup", f"Clean up artist names of {len(todo)} songs", job_artist_cleanup, todo)
    yield
    http.save_usage()  # API call counts survive restarts


app = FastAPI(title="Music Organizer", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.globals.update(VARIANTS=VARIANTS, VARIANT_LABELS=VARIANT_LABELS, EDITABLE_FIELDS=EDITABLE_FIELDS,
                             # changes whenever style.css changes, so browsers never use a stale cached copy
                             asset_version=int((HERE / "static" / "style.css").stat().st_mtime))


def cfg() -> Config:
    return load_config()


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    return templates.TemplateResponse(request, name, {"cfg": cfg(), **ctx})


# ---------------- background jobs ----------------

def _session() -> Session:
    return Session(get_engine())


def job_export(ctx: jobs.JobContext) -> str:
    with _session() as s:
        r = export_all(s, cfg())
    return (f"{r.playlists_written} playlists, {r.entries_written} entries, {r.missing_files} not downloaded yet, "
            f"{r.tags_updated} files retagged.")


def request_export() -> None:
    with _session() as s:
        pending = s.exec(select(Job).where(Job.kind == "export", Job.status == "queued")).first()
    if not pending:
        jobs.submit("export", "Export playlists", job_export)


def job_import(ctx: jobs.JobContext, url: str, name: str) -> str:
    with _session() as s:
        r = import_playlist(s, cfg(), url, name, progress=ctx.progress)
    msg = (f"'{r.playlist_name}': {r.new_tracks} new, {r.existing_tracks} already known, "
           f"{r.added_to_playlist} added to playlist.")
    if r.unavailable:
        msg += f" {len(r.unavailable)} were already deleted/private on YouTube (flagged for review)."
    if r.newly_dead:
        msg += f" Newly unavailable since last import: {', '.join(r.newly_dead[:10])}"
    if r.notes:
        msg += " Note: " + "; ".join(sorted(r.notes))
    if r.new_track_ids and cfg().music_db_lookup:
        jobs.submit_tracks("check", f"Check {len(r.new_track_ids)} new songs against databases", job_check_db,
                    r.new_track_ids)
        msg += " Checking the new songs against music databases next."
    request_export()
    return msg


def job_check_db(ctx: jobs.JobContext, track_ids: list[int], accept: bool = False) -> str:
    """accept: use the doubtful entry each song has ("Use this entry"), as if it had matched."""
    c = cfg()
    if not c.music_db_lookup:
        return "Database check is turned off in Settings."
    counts: dict[str, int] = {}
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("check", tid, ctx):
            track = s.get(Track, tid)
            if track is None:
                continue
            ctx.progress(i - 1, len(track_ids), f"{track.artist} - {track.title}".strip(" -"))
            chosen = track.db_id if accept and track.db_status == "doubt" else ""
            # Start from what the video says (hints and locked fields stay), never from the last answer.
            first_log = last_log_id(s)
            before = start_from_video(s, track, c)
            status = check_track(s, track, c, accept=chosen)
            if chosen and status == "matched" and track.db_id == chosen:
                track.data_approved = True  # you chose this entry: its names are yours too
            if status == "unavailable":
                restore(track, before)  # databases unreachable: keep the previous names
            elif before["series"] and not track.series and http.is_down("anisongdb"):
                # the song search ('which anime is this song from?') was unreachable: keep the anime found before
                track.series, track.theme = before["series"], before["theme"]
            log_net_changes(s, track, before, first_log)
            counts[status] = counts.get(status, 0) + 1
            if status != "matched" and track.cover_source == "database":
                redetect_cover(s, track)  # the database cover belonged to the old match
            sync_track_file(s, track, c)
            s.commit()
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    return (f"Checked {len(track_ids)}: {counts.get('matched', 0)} found in a database, "
            f"{counts.get('doubt', 0)} found but length/variant doesn't fit (see note), "
            f"{counts.get('not_found', 0)} not found, {counts.get('unavailable', 0)} databases unreachable.")


def job_redetect_covers(ctx: jobs.JobContext, track_ids: list[int], force: bool = False) -> str:
    c = cfg()
    counts: dict[str, int] = {}
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("covers", tid, ctx):
            track = s.get(Track, tid)
            if track is None:
                continue
            ctx.progress(i - 1, len(track_ids), track.title)
            if c.music_db_lookup and (track.db_dirty or not track.db_status):
                check_track(s, track, c)  # name changed since the last check: find the right cover
            result = redetect_cover(s, track, force=force)
            counts[result] = counts.get(result, 0) + 1
            sync_track_file(s, track, c)
            s.commit()
    ctx.progress(len(track_ids), len(track_ids), "")
    return (f"{counts.get('database', 0)} official covers, {counts.get('youtube', 0)} YouTube thumbnails, "
            f"{counts.get('kept', 0)} kept (uploaded by you), {counts.get('none', 0)} without cover.")


def job_rename_all(ctx: jobs.JobContext) -> str:
    """After the folder/file name settings changed: move every downloaded file to its new name."""
    c = cfg()
    with _session() as s:
        ids = [f.track_id for f in s.exec(select(AudioFile))]
    for i, tid in enumerate(ids, start=1):
        with _session() as s:
            ctx.progress(i - 1, len(ids), "")
            sync_track_file(s, s.get(Track, tid), c)
            s.commit()
    request_export()
    return f"Renamed {len(ids)} files to the new naming."


def changed_track_ids(session: Session) -> list[int]:
    """Songs whose name changed since their last database check, or that were never checked."""
    return list(session.exec(select(Track.id).where(or_(Track.db_dirty == True, Track.db_status == ""))))  # noqa: E712


def job_redetect(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    c = cfg()
    changed = 0
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("redetect", tid, ctx):
            track = s.get(Track, tid)
            ctx.progress(i - 1, len(track_ids), track.title)
            if redetect_track(s, track, c):
                changed += 1
                sync_track_file(s, track, c)
            s.commit()
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    return (f"{changed} of {len(track_ids)} songs got new names (now in Review). "
            "Locked fields were left alone.")


def job_download(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    c = cfg()
    ok, failed = 0, []
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("download", tid, ctx):
            track = s.get(Track, tid)
            ctx.progress(i - 1, len(track_ids), f"{track.artist} - {track.title}")
            try:
                download_track(s, track, c)
                ok += 1
            except Exception as e:  # noqa: BLE001
                failed.append(f"{track.title}: {str(e)[:120]}")
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    msg = f"Downloaded {ok}/{len(track_ids)}."
    if failed:
        msg += " Failed: " + " | ".join(failed[:8])
    return msg


# ---------------- view helpers ----------------

def track_view(session: Session, c: Config, track: Track) -> dict:
    src = preferred_source(session, track)
    f = audio_file_for(session, track.id)
    has_file = file_exists(c, f)
    # Downloaded: the real file name. Not yet: the name it *will* get (same template).
    filename = (Path(f.path).name if has_file
                else render_relative_path(track, c, c.audio_format).name)
    pending = jobs.pending_for(track.id)
    dead = src is not None and not src.alive
    # Not in a database (and not approved by you) / no cover (and you didn't choose "no cover").
    no_db = not track.user_approved and (track.db_status != "matched" or track.db_dirty)
    no_cover = not track.cover_path and track.cover_source != "none"
    data_conflict = track.data_conflict
    return {
        "no_db": no_db, "no_cover": no_cover, "data_conflict": data_conflict,
        "needs_fixing": dead or src is None or no_db or no_cover or data_conflict,
        "pending": bool(pending), "db_queued": "check" in pending, "cover_queued": "covers" in pending,
        "queued": "download" in pending,
        "t": track, "src": src, "file": f, "has_file": has_file, "filename": filename,
        "dead": src is not None and not src.alive, "playlists": playlist_names_for(session, track.id),
    }


def render_row(request: Request, session: Session, track: Track, **extra) -> HTMLResponse:
    playlists = list(session.exec(select(Playlist).order_by(Playlist.name)))
    return render(request, "_track_row.html", r={**track_view(session, cfg(), track), **extra}, playlists=playlists)


SORT_KEYS = {
    "title": lambda r: r["t"].title.lower(),
    "artist": lambda r: r["t"].artist.lower(),
    "series": lambda r: r["t"].series.lower(),
    "category": lambda r: r["t"].category.lower(),
    "variant": lambda r: r["t"].variant,
    "theme": lambda r: r["t"].theme.lower(),
    "file": lambda r: r["filename"].lower(),
    "playlists": lambda r: ", ".join(r["playlists"]).lower(),
}


def after_track_change(session: Session, track: Track) -> None:
    sync_track_file(session, track, cfg())
    session.commit()
    request_export()


# ---------------- library ----------------

STATUS_TABS = {
    "": ("All songs", lambda r: True),
    "fix": ("Needs fixing", lambda r: r["needs_fixing"]),
    "missing": ("Not downloaded", lambda r: not r["has_file"] and not r["dead"]),
    "dead": ("Video gone", lambda r: r["dead"] or not r["src"]),
    "nodb": ("Not in database", lambda r: r["no_db"]),
    "data": ("Data to check", lambda r: r["data_conflict"]),
    "nocover": ("Cover missing", lambda r: r["no_cover"]),
}


def library_rows(session: Session, c: Config, q: str, playlist: int | None, status: str, sort: str,
                 dir: str) -> tuple[list[dict], list[tuple[str, str, int]]]:
    """(rows of the current tab, in display order; [(tab key, label, count)])."""
    stmt = select(Track)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Track.title.ilike(like), Track.artist.ilike(like), Track.series.ilike(like)))
    if playlist:
        stmt = stmt.join(PlaylistEntry, PlaylistEntry.track_id == Track.id).where(PlaylistEntry.playlist_id == playlist)
        stmt = stmt.order_by(PlaylistEntry.position)
    else:
        stmt = stmt.order_by(Track.category, Track.series, Track.artist, Track.title)
    all_rows = [track_view(session, c, t) for t in session.exec(stmt.limit(3000))]
    tabs = [(key, label, sum(1 for r in all_rows if pred(r))) for key, (label, pred) in STATUS_TABS.items()]
    rows = [r for r in all_rows if STATUS_TABS.get(status, STATUS_TABS[""])[1](r)]
    if sort in SORT_KEYS:  # click a column header: ascending, click again: descending
        rows.sort(key=lambda r: (SORT_KEYS[sort](r) == "", SORT_KEYS[sort](r)), reverse=dir == "desc")
        if dir == "desc":  # keep empty values at the bottom either way
            rows.sort(key=lambda r: SORT_KEYS[sort](r) == "")
    return rows, tabs


@app.get("/", response_class=HTMLResponse)
def library(request: Request, session: SessionDep, q: str = "", playlist: int | None = None, status: str = "",
            sort: str = "", dir: str = "asc"):
    c = cfg()
    if status in ("check", "review"):  # old links
        status = "fix"
    rows, tabs = library_rows(session, c, q, playlist, status, sort, dir)
    playlists = list(session.exec(select(Playlist).order_by(Playlist.name)))
    return render(request, "library.html", rows=rows, q=q, playlist=playlist, status=status, playlists=playlists,
                  tabs=tabs, back=request.url.query, labels=labels_found(session, c), sort=sort, dir=dir,
                  changed_count=len(changed_track_ids(session)),
                  ffmpeg_ok=ffmpeg_available(c))


@app.get("/library-state")
def library_state(session: SessionDep, q: str = "", playlist: int | None = None, status: str = "", sort: str = "",
                  dir: str = "asc"):
    """Polled by the library page: tab counts + which songs belong in the current tab, so counts update live and
    songs move in/out of tabs ("Needs fixing" -> done) while checks and downloads run."""
    if status in ("check", "review"):
        status = "fix"
    rows, tabs = library_rows(session, cfg(), q, playlist, status, sort, dir)
    return JSONResponse({"counts": {key: n for key, _label, n in tabs}, "ids": [r["t"].id for r in rows],
                         "pending": any(r["pending"] for r in rows)})


def labels_found(session: Session, c: Config) -> dict[str, list[list[str]]]:
    """Values already in the library, per field, as [value, label] pairs, for the 'Labels found' picker."""
    def distinct(col) -> list[str]:
        return sorted({v for v in session.exec(select(col).distinct()) if v}, key=str.lower)
    return {
        "title": [[v, v] for v in distinct(Track.title)],
        "artist": [[v, v] for v in distinct(Track.artist)],
        "series": [[v, v] for v in distinct(Track.series)],
        "category": [[v, v] for v in sorted({*c.categories, *distinct(Track.category)}, key=str.lower)],
        "variant": [[v, VARIANT_LABELS[v]] for v in VARIANTS],
        "year": [[v, v] for v in distinct(Track.year)],
        "theme": [[v, v] for v in sorted({"OP", "ED", "OST", *distinct(Track.theme)}, key=str.lower)],
    }


ROW_ACTIONS = ("approve", "unapprove", "db-search", "db-accept", "db-notfound", "cover-find", "cover-thumbnail",
               "cover-none", "data-approve", "data-unapprove", "reveal")


def reject_entry(session: Session, track: Track) -> None:
    """"Not in DB": the found entry is wrong. It is never matched again, and the names it gave go back to what
    the video says (hints and locked fields stay)."""
    first = last_log_id(session)
    mark_not_found(session, track)
    before = start_from_video(session, track, cfg())
    log_net_changes(session, track, before, first)


def reveal_in_explorer(path: Path) -> None:
    """Open the file browser with this file selected."""
    if sys.platform == "win32":
        subprocess.Popen(["explorer", f"/select,{path}"])  # noqa: S603,S607
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])  # noqa: S603,S607
    else:
        subprocess.Popen(["xdg-open", str(path.parent)])  # noqa: S603,S607


@app.post("/tracks/{track_id}/act/{action}", response_class=HTMLResponse)
def row_action(request: Request, track_id: int, action: str, session: SessionDep):
    """The pipeline step menus (Song / Database / Cover) post here; returns the updated row."""
    track = session.get(Track, track_id) or _404()
    if action not in ROW_ACTIONS:
        _404()
    extra: dict = {}
    if action == "approve":
        approve(track, session)
    elif action == "unapprove":
        unapprove(track)
    elif action == "data-approve":
        track.data_approved = True
    elif action == "data-unapprove":
        track.data_approved = False
    elif action == "reveal":
        f = audio_file_for(session, track.id)
        if file_exists(cfg(), f):
            from music_organizer.services.library import absolute_path  # noqa: PLC0415
            reveal_in_explorer(absolute_path(cfg(), f))
        return Response(status_code=204)
    elif action == "db-search":
        jobs.submit_tracks("check", f"Check {track.title}", job_check_db, [track_id])
    elif action == "db-accept":
        jobs.submit_tracks("check", f"Use the entry for {track.title}", job_check_db, [track_id], True)
    elif action == "db-notfound":
        reject_entry(session, track)
    elif action == "cover-find":
        jobs.submit_tracks("covers", f"Cover for {track.title}", job_redetect_covers, [track_id], True)
    elif action == "cover-thumbnail":
        use_thumbnail(session, track)
    elif action == "cover-none":
        remove_cover(session, track)
    session.add(track)
    session.commit()
    if action in ("approve", "db-notfound", "cover-thumbnail", "cover-none"):
        after_track_change(session, track)  # re-embed the cover in the file
    return render_row(request, session, track, **extra)


@app.post("/tracks/{track_id}/download-row", response_class=HTMLResponse)
def row_download(request: Request, track_id: int, session: SessionDep):
    """Pipeline 'File' step: queue a download, show it as queued."""
    track = session.get(Track, track_id) or _404()
    jobs.submit_tracks("download", f"Download {track.title}", job_download, [track_id])
    return render_row(request, session, track)


@app.get("/recheck-button", response_class=HTMLResponse)
def recheck_button(request: Request, session: SessionDep):
    return render(request, "_recheck_button.html", changed_count=len(changed_track_ids(session)))


@app.post("/tracks/{track_id}/playlist/{playlist_id}")
def toggle_playlist(track_id: int, playlist_id: int, session: SessionDep, member: Annotated[bool, Form()] = False):
    """Tick box in the row's playlist menu."""
    session.get(Track, track_id) or _404()
    session.get(Playlist, playlist_id) or _404()
    (add_to_playlist if member else remove_from_playlist)(session, playlist_id, track_id)
    session.commit()
    request_export()
    return Response(status_code=204)


@app.post("/tracks/bulk-playlist")
def bulk_playlist(session: SessionDep, playlist_id: Annotated[int, Form()], ids: Annotated[list[int], Form()] = [],
                  member: Annotated[bool, Form()] = False):
    """Tick box in the Actions playlist menu: add / remove all selected songs."""
    session.get(Playlist, playlist_id) or _404()
    for tid in ids:
        (add_to_playlist if member else remove_from_playlist)(session, playlist_id, tid)
    session.commit()
    request_export()
    return Response(status_code=204)


@app.post("/tracks/{track_id}/check")
def detail_check(track_id: int, session: SessionDep):
    track = session.get(Track, track_id) or _404()
    jobs.submit_tracks("check", f"Check {track.title}", job_check_db, [track_id])
    return _back(track_id)


@app.post("/tracks/{track_id}/redetect-cover")
def detail_cover(track_id: int, session: SessionDep):
    track = session.get(Track, track_id) or _404()
    jobs.submit_tracks("covers", f"Cover for {track.title}", job_redetect_covers, [track_id], True)
    return _back(track_id)


@app.get("/tracks/{track_id}/row", response_class=HTMLResponse)
def track_row(request: Request, track_id: int, session: SessionDep):
    track = session.get(Track, track_id) or _404()
    return render_row(request, session, track)


@app.get("/tracks/{track_id}/edit/{field}", response_class=HTMLResponse)
def edit_cell(request: Request, track_id: int, field: str, session: SessionDep):
    track = session.get(Track, track_id) or _404()
    if field not in EDITABLE_FIELDS:
        _404()
    return render(request, "_edit_cell.html", t=track, field=field, value=getattr(track, field))


@app.post("/tracks/{track_id}/field/{field}", response_class=HTMLResponse)
def save_cell(request: Request, track_id: int, field: str, session: SessionDep, value: Annotated[str, Form()] = "",
              mark: Annotated[str, Form()] = "hint", page: Annotated[str, Form()] = ""):
    """💡 / 🔒 / 🗑 of one field (table cell, or the song page with page=detail)."""
    track = session.get(Track, track_id) or _404()
    if field not in EDITABLE_FIELDS:
        _404()
    try:
        apply_mark(session, track, field, value, mark)
    except EditError as e:
        session.rollback()
        if page == "detail":
            return _back(track_id, str(e))
        return render(request, "_edit_cell.html", t=track, field=field, value=value, error=str(e))
    after_track_change(session, track)
    if page == "detail":
        return _back(track_id)
    return render_row(request, session, track)


def apply_mark(session: Session, track: Track, field: str, value: str, mark: str) -> None:
    """mark: hint (💡) | lock (🔒) | reset (🗑: forget hint/lock, back to the video's value as on import)."""
    if mark == "reset":
        reset_field(session, track, field, cfg())
    else:
        set_field(session, track, field, value, origin="manual", lock=mark == "lock")


def job_reset_fields(ctx: jobs.JobContext, track_ids: list[int], field_names: list[str]) -> str:
    c = cfg()
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("redetect", tid, ctx):
            track = s.get(Track, tid)
            if track is None:
                continue
            ctx.progress(i - 1, len(track_ids), track.title)
            for f in field_names:
                reset_field(s, track, f, c)
            sync_track_file(s, track, c)
            s.commit()
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    return (f"Reset {', '.join(field_names)} of {len(track_ids)} songs to what their videos say. "
            "Check the database to find their names again.")


@app.post("/tracks/bulk")
def bulk_edit(session: SessionDep, action: Annotated[str, Form()], ids: Annotated[list[int], Form()] = [],
              playlist_id: Annotated[int | None, Form()] = None, back: Annotated[str, Form()] = "",
              value_title: Annotated[str, Form()] = "", value_artist: Annotated[str, Form()] = "",
              value_series: Annotated[str, Form()] = "", value_category: Annotated[str, Form()] = "",
              value_variant: Annotated[str, Form()] = "", value_year: Annotated[str, Form()] = "",
              value_theme: Annotated[str, Form()] = ""):
    """Every button in the selection bar posts here with its own `action`:
    download | approve | redetect | add-playlist | remove-playlist:<id> | set:<field> (uses value_<field>)
    """
    values = dict(title=value_title, artist=value_artist, series=value_series, category=value_category,
                  variant=value_variant, year=value_year, theme=value_theme)
    back_url = "/" + (f"?{back}" if back else "")
    if action == "recheck-changed":  # works without a selection
        changed = changed_track_ids(session)
        if changed:
            jobs.submit_tracks("check", f"Recheck {len(changed)} changed songs", job_check_db, changed)
        return RedirectResponse(back_url, status_code=303)
    tracks = [t for t in (session.get(Track, i) for i in ids) if t]
    if not tracks:
        return RedirectResponse(back_url, status_code=303)
    if action == "check":
        jobs.submit_tracks("check", f"Check {len(tracks)} songs against databases", job_check_db, [t.id for t in tracks])
        return RedirectResponse(back_url, status_code=303)
    if action == "covers":
        jobs.submit_tracks("covers", f"Re-detect covers of {len(tracks)} songs", job_redetect_covers,
                    [t.id for t in tracks])
        return RedirectResponse(back_url, status_code=303)
    if action == "download":
        jobs.submit_tracks("download", f"Download {len(tracks)} songs", job_download, [t.id for t in tracks])
        return RedirectResponse(back_url, status_code=303)
    if action == "redetect":
        jobs.submit_tracks("redetect", f"Re-detect names of {len(tracks)} songs", job_redetect, [t.id for t in tracks])
        return RedirectResponse(back_url, status_code=303)
    if action == "accept":  # bulk "Use the found entry" (songs with a doubtful one)
        ids_ = [t.id for t in tracks if t.db_status == "doubt"]
        if ids_:
            jobs.submit_tracks("check", f"Use the found entry of {len(ids_)} songs", job_check_db, ids_, True)
        return RedirectResponse(back_url, status_code=303)
    if action == "reset":  # bulk "Not in DB"
        for t in tracks:
            reject_entry(session, t)
        session.commit()
        for t in tracks:
            sync_track_file(session, t, cfg())
        session.commit()
        request_export()
        return RedirectResponse(back_url, status_code=303)
    if action == "reset-names":  # every name field back to the video; locks stay (absolutely true)
        names = ["title", "artist", "series", "theme", "category", "variant"]
        for t in tracks:
            t.hinted_fields = []
            t.user_approved = t.data_approved = False
            session.add(t)
        session.commit()
        jobs.submit_tracks("redetect", f"Reset the names of {len(tracks)} songs", job_reset_fields,
                           [t.id for t in tracks if True], names)
        return RedirectResponse(back_url, status_code=303)
    if action == "forget-rejections":  # entries marked "not in DB / wrong" may be found again
        for t in tracks:
            t.db_rejected = []
            t.db_dirty = True  # "Recheck changed songs" picks them up
            session.add(t)
        session.commit()
        return RedirectResponse(back_url, status_code=303)
    if action == "approve-data":
        for t in tracks:
            t.data_approved = True
            session.add(t)
        session.commit()
        return RedirectResponse(back_url, status_code=303)
    if action in ("approve", "checked"):
        for t in tracks:
            approve(t, session)
            session.add(t)
        session.commit()
        for t in tracks:
            sync_track_file(session, t, cfg())  # a discarded database cover leaves the file too
        session.commit()
        return RedirectResponse(back_url, status_code=303)
    kind, _, arg = action.partition(":")
    if action == "add-playlist" and playlist_id:
        for t in tracks:
            add_to_playlist(session, playlist_id, t.id)
    elif kind == "remove-playlist" and arg.isdigit():
        for t in tracks:
            remove_from_playlist(session, int(arg), t.id)
    elif kind == "reset" and arg in EDITABLE_FIELDS:  # 🗑 on one bulk line
        jobs.submit_tracks("redetect", f"Reset {arg} of {len(tracks)} songs", job_reset_fields,
                           [t.id for t in tracks], [arg])
        return RedirectResponse(back_url, status_code=303)
    elif kind in ("set", "setlock"):
        if arg not in EDITABLE_FIELDS:
            return RedirectResponse(back_url, status_code=303)
        try:
            for t in tracks:
                set_field(session, t, arg, values[arg], origin="manual", lock=kind == "setlock")
        except EditError:
            session.rollback()
            return RedirectResponse(back_url, status_code=303)
    session.commit()
    for t in tracks:
        sync_track_file(session, t, cfg())
    session.commit()
    request_export()
    return RedirectResponse(back_url, status_code=303)


# ---------------- track detail ----------------

@app.get("/tracks/{track_id}", response_class=HTMLResponse)
def track_detail(request: Request, track_id: int, session: SessionDep, error: str = ""):
    track = session.get(Track, track_id) or _404()
    sources = list(session.exec(select(Source).where(Source.track_id == track_id).order_by(Source.id)))
    member_ids = {e.playlist_id for e in session.exec(select(PlaylistEntry).where(PlaylistEntry.track_id == track_id))}
    playlists = list(session.exec(select(Playlist).order_by(Playlist.name)))
    aka = {"Artist": [alias_service.names(session, "artist", a)[1:] for a in split_artists(track.artist)],
           "Title": [alias_service.names(session, "title", track.title)[1:]],
           "Series": [alias_service.names(session, "series", track.series)[1:]] if track.series else []}
    aka = {k: sorted({n for group in v for n in group}) for k, v in aka.items()}
    return render(request, "track.html", r=track_view(session, cfg(), track), sources=sources, aka=aka,
                  changes=history(session, track_id), playlists=playlists, member_ids=member_ids, error=error)


@app.post("/tracks/{track_id}/fields")
def save_fields(request: Request, track_id: int, session: SessionDep,
                title: Annotated[str, Form()], artist: Annotated[str, Form()] = "",
                series: Annotated[str, Form()] = "", category: Annotated[str, Form()] = "",
                variant: Annotated[str, Form()] = "original", year: Annotated[str, Form()] = "",
                lock: Annotated[bool, Form()] = False):
    track = session.get(Track, track_id) or _404()
    try:
        for name, val in dict(title=title, artist=artist, series=series, category=category,
                              variant=variant, year=year).items():
            if val.strip() != getattr(track, name):
                set_field(session, track, name, val, origin="manual", lock=lock)
    except EditError as e:
        session.rollback()
        return _back(track_id, str(e))
    after_track_change(session, track)
    return _back(track_id)


@app.post("/tracks/{track_id}/lock")
def toggle_lock(track_id: int, session: SessionDep, field: Annotated[str, Form()] = "",
                locked: Annotated[bool, Form()] = False):
    track = session.get(Track, track_id) or _404()
    set_lock(session, track, field or None, locked)
    session.commit()
    return _back(track_id)


@app.post("/tracks/{track_id}/reviewed")
def mark_reviewed(track_id: int, session: SessionDep, value: Annotated[bool, Form()] = True):
    track = session.get(Track, track_id) or _404()
    approve(track, session) if value else unapprove(track)
    session.add(track)
    after_track_change(session, track)
    return _back(track_id)


@app.post("/tracks/{track_id}/data-approval")
def data_approval(track_id: int, session: SessionDep, value: Annotated[bool, Form()] = True):
    track = session.get(Track, track_id) or _404()
    track.data_approved = value
    session.add(track)
    session.commit()
    return _back(track_id)


@app.post("/tracks/{track_id}/undo/{change_id}")
def undo(track_id: int, change_id: int, session: SessionDep):
    try:
        track = undo_change(session, change_id)
    except EditError as e:
        return _back(track_id, str(e))
    after_track_change(session, track)
    return _back(track_id)


@app.post("/tracks/{track_id}/download")
def download(track_id: int, session: SessionDep):
    track = session.get(Track, track_id) or _404()
    jobs.submit_tracks("download", f"Download {track.title}", job_download, [track_id])
    return _back(track_id)


@app.post("/tracks/{track_id}/sources")
def add_source(track_id: int, session: SessionDep, url: Annotated[str, Form()]):
    track = session.get(Track, track_id) or _404()
    try:
        with yt_dlp.YoutubeDL(base_opts(cfg(), skip_download=True, noplaylist=True)) as ydl:
            http.acquire("youtube")
            info = ydl.extract_info(url.strip(), download=False)
    except Exception as e:  # noqa: BLE001
        return _back(track_id, f"Couldn't read that URL: {str(e)[:200]}")
    platform = (info.get("extractor_key") or "web").lower()
    ext_id = str(info.get("id"))
    existing = session.exec(select(Source).where(Source.platform == platform, Source.external_id == ext_id)).first()
    if existing and existing.track_id != track_id:
        return _back(track_id, f"That upload already belongs to another track (#{existing.track_id})")
    src = existing or Source(track_id=track_id, platform=platform, external_id=ext_id,
                             url=info.get("webpage_url") or url.strip())
    snapshot_source(src, info)
    src.alive, src.rejected, src.unavailable_reason = True, False, ""
    session.add(src)
    session.flush()
    track.preferred_source_id = src.id
    session.add(track)
    session.commit()
    return _back(track_id)


@app.post("/tracks/{track_id}/sources/{source_id}/{action}")
def source_action(track_id: int, source_id: int, action: str, session: SessionDep):
    track = session.get(Track, track_id) or _404()
    src = session.get(Source, source_id)
    if src is None or src.track_id != track_id:
        _404()
    if action == "prefer":
        track.preferred_source_id = src.id
        src.rejected = False
    elif action == "reject":
        src.rejected = True
        if track.preferred_source_id == src.id:
            track.preferred_source_id = None
    elif action == "unreject":
        src.rejected = False
    session.add_all([track, src])
    session.commit()
    after_track_change(session, track)
    return _back(track_id)


@app.post("/tracks/{track_id}/playlists")
def track_playlists(track_id: int, session: SessionDep, playlist_id: Annotated[int, Form()],
                    member: Annotated[bool, Form()] = False):
    session.get(Track, track_id) or _404()
    if member:
        add_to_playlist(session, playlist_id, track_id)
    else:
        remove_from_playlist(session, playlist_id, track_id)
    session.commit()
    request_export()
    return _back(track_id)


@app.post("/tracks/{track_id}/cover")
async def upload_cover(track_id: int, session: SessionDep, image: UploadFile, back: Annotated[str, Form()] = ""):
    track = session.get(Track, track_id) or _404()
    try:
        jpeg = normalize_cover(await image.read())
    except Exception:  # noqa: BLE001
        return _back(track_id, "That file isn't an image I can read")
    track.cover_path = save_cover(get_data_dir(), track.id, jpeg)
    track.cover_source = "manual"
    session.add(track)
    after_track_change(session, track)
    if back:  # uploaded from the library row menu
        return RedirectResponse("/" + (f"?{back}" if back != "-" else ""), status_code=303)
    return _back(track_id)


@app.get("/covers/{track_id}")
def cover(track_id: int, session: SessionDep):
    track = session.get(Track, track_id)
    if track and track.cover_path:
        path = get_data_dir() / track.cover_path
        if path.exists():
            return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-cache"})
    return Response(status_code=404)


@app.get("/audio/{track_id}")
def audio(track_id: int, session: SessionDep):
    f = audio_file_for(session, track_id)
    c = cfg()
    if not file_exists(c, f):
        return Response(status_code=404)
    return FileResponse(c.library_path / f.path)


# ---------------- playlists ----------------

@app.get("/playlists", response_class=HTMLResponse)
def playlists_page(request: Request, session: SessionDep, error: str = ""):
    pls = list(session.exec(select(Playlist).order_by(Playlist.name)))
    counts = {p.id: len(playlist_tracks(session, p.id)) for p in pls}
    c = cfg()
    missing = {p.id: sum(1 for _e, t in playlist_tracks(session, p.id)
                         if not file_exists(c, audio_file_for(session, t.id))) for p in pls}
    return render(request, "playlists.html", playlists=pls, counts=counts, missing=missing, error=error)


@app.post("/playlists")
def new_playlist(session: SessionDep, name: Annotated[str, Form()]):
    try:
        pl = create_playlist(session, name)
    except PlaylistError as e:
        return RedirectResponse(f"/playlists?error={quote(str(e))}", status_code=303)
    session.commit()
    request_export()
    return RedirectResponse(f"/playlists/{pl.id}", status_code=303)


@app.get("/playlists/{playlist_id}", response_class=HTMLResponse)
def playlist_page(request: Request, playlist_id: int, session: SessionDep, error: str = ""):
    pl = session.get(Playlist, playlist_id) or _404()
    c = cfg()
    rows = [track_view(session, c, t) for _e, t in playlist_tracks(session, playlist_id)]
    return render(request, "playlist.html", pl=pl, rows=rows, error=error)


@app.post("/playlists/{playlist_id}/category", response_class=HTMLResponse)
def playlist_category(playlist_id: int, session: SessionDep, category: Annotated[str, Form()] = ""):
    """Saved while typing: the playlist's default category is set on every song in it whose category is only a
    guess (not detected from a real signal, not chosen by you). Returns a small status text."""
    pl = session.get(Playlist, playlist_id) or _404()
    pl.default_category = category.strip()
    session.add(pl)
    changed = apply_playlist_category(session, pl)
    session.commit()
    for t in changed:
        sync_track_file(session, t, cfg())
    session.commit()
    if changed:
        request_export()
    if not pl.default_category:
        return HTMLResponse('<span class="muted small">Saved: no default category</span>')
    return HTMLResponse(f'<span class="muted small">Saved ✓ · {len(changed)} song{"" if len(changed) == 1 else "s"} '
                        f'updated</span>')


@app.post("/playlists/{playlist_id}/rename")
def playlist_rename(playlist_id: int, session: SessionDep, name: Annotated[str, Form()]):
    pl = session.get(Playlist, playlist_id) or _404()
    try:
        rename_playlist(session, pl, name)
    except PlaylistError as e:
        return RedirectResponse(f"/playlists/{playlist_id}?error={quote(str(e))}", status_code=303)
    session.commit()
    request_export()
    return RedirectResponse(f"/playlists/{playlist_id}", status_code=303)


@app.post("/playlists/{playlist_id}/delete")
def playlist_delete(playlist_id: int, session: SessionDep):
    pl = session.get(Playlist, playlist_id) or _404()
    delete_playlist(session, pl)
    session.commit()
    request_export()
    return RedirectResponse("/playlists", status_code=303)


@app.post("/playlists/{playlist_id}/tracks/{track_id}/{action}")
def playlist_track_action(playlist_id: int, track_id: int, action: str, session: SessionDep):
    if action == "up":
        move_in_playlist(session, playlist_id, track_id, -1)
    elif action == "down":
        move_in_playlist(session, playlist_id, track_id, 1)
    elif action == "remove":
        remove_from_playlist(session, playlist_id, track_id)
    session.commit()
    request_export()
    return RedirectResponse(f"/playlists/{playlist_id}", status_code=303)


@app.post("/playlists/{playlist_id}/download")
def playlist_download(playlist_id: int, session: SessionDep, back: Annotated[str, Form()] = ""):
    pl = session.get(Playlist, playlist_id) or _404()
    c = cfg()
    ids = [t.id for _e, t in playlist_tracks(session, playlist_id)
           if not file_exists(c, audio_file_for(session, t.id))]
    if ids:
        jobs.submit_tracks("download", f"Download {len(ids)} missing from {pl.name}", job_download, ids)
    return RedirectResponse("/playlists" if back == "list" else f"/playlists/{playlist_id}", status_code=303)


# ---------------- import / export / jobs ----------------

@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request):
    return render(request, "import.html")


@app.post("/import")
def start_import(url: Annotated[str, Form()], name: Annotated[str, Form()] = "", back: Annotated[str, Form()] = ""):
    jobs.submit("import", f"Import {name or url}", job_import, url.strip(), name.strip())
    # "Re-sync from YouTube" buttons come back to their page (only local paths)
    return RedirectResponse(back if back.startswith("/playlists") else "/import", status_code=303)


@app.post("/export")
def start_export():
    jobs.submit("export", "Refresh playlists", job_export)
    return RedirectResponse("/playlists", status_code=303)


@app.get("/jobs", response_class=HTMLResponse)
def jobs_panel(request: Request, session: SessionDep):
    return render(request, "_jobs.html", jobs=jobs.recent_jobs(session))


# ---------------- alternative names ----------------

@app.get("/names", response_class=HTMLResponse)
def names_page(request: Request, session: SessionDep, kind: str = "artist", q: str = ""):
    stmt = select(Alias).where(Alias.kind == kind)
    if q:
        stmt = stmt.where(or_(Alias.canonical.ilike(f"%{q}%"), Alias.name.ilike(f"%{q}%")))
    groups: dict[str, list[Alias]] = {}
    for a in session.exec(stmt.order_by(Alias.canonical, Alias.name).limit(5000)):
        groups.setdefault(a.canonical, []).append(a)
    return render(request, "names.html", kind=kind, q=q, groups=groups, kinds=alias_service.KINDS)


@app.post("/names")
def names_add(session: SessionDep, kind: Annotated[str, Form()], canonical: Annotated[str, Form()],
              name: Annotated[str, Form()]):
    if kind in alias_service.KINDS and canonical.strip() and name.strip():
        existing = alias_service.canonical(session, kind, name)
        if existing and existing != canonical.strip():  # moving a name to another canonical
            for a in session.exec(select(Alias).where(Alias.kind == kind,
                                                      Alias.name_key == alias_service.key(name))):
                session.delete(a)
            session.flush()
        alias_service.add(session, kind, canonical.strip(), [name.strip()], "manual")
        session.commit()
    return RedirectResponse(f"/names?kind={kind}", status_code=303)


@app.post("/names/{alias_id}/prefer")
def names_prefer(alias_id: int, session: SessionDep, kind: Annotated[str, Form()] = "artist"):
    """★: use this name as the library name; songs using the group's names switch to it."""
    changed = alias_service.prefer(session, alias_id)
    session.commit()
    for t in changed:
        sync_track_file(session, t, cfg())
    session.commit()
    if changed:
        request_export()
    return RedirectResponse(f"/names?kind={kind}", status_code=303)


@app.post("/names/{alias_id}/delete")
def names_delete(alias_id: int, session: SessionDep, kind: Annotated[str, Form()] = "artist"):
    alias_service.remove(session, alias_id)
    session.commit()
    return RedirectResponse(f"/names?kind={kind}", status_code=303)


# ---------------- artist cleanup ----------------

def artist_cleanup_needed(session: Session) -> list[int]:
    """Songs whose artist/title aren't in the clean format yet (comma list, no feat. in the title...)."""
    todo = []
    for t in session.exec(select(Track)):
        artist, title = finalize(t.artist, t.title, t.variant)
        if artist != t.artist or (title != t.title and not t.is_locked("title")) or t.variant not in VARIANTS:
            todo.append(t.id)
    return todo


def job_artist_cleanup(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    c = cfg()
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("cleanup", tid, ctx):
            t = s.get(Track, tid)
            if t is None:
                continue
            ctx.progress(i - 1, len(track_ids), t.title)
            if t.variant not in VARIANTS:  # e.g. the old "tv_size", which is no longer a variant
                t.variant = "original"
                t.db_dirty = True
            artist, title = finalize(t.artist, t.title, t.variant)
            if title != t.title and not t.is_locked("title"):
                set_field(s, t, "title", title, origin="cleanup")
            if artist != t.artist:  # format-only change: applied even to hand-edited artists
                was_locked = t.is_locked("artist")
                set_field(s, t, "artist", artist, origin="manual" if was_locked else "cleanup")
            sync_track_file(s, t, c)
            s.commit()
    request_export()
    return f"Cleaned up {len(track_ids)} artist fields (comma lists, featured artists and remixers added)."


# ---------------- settings ----------------

@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, saved: bool = False, error: str = ""):
    c = cfg()
    from music_organizer.metadata.fingerprint import fpcalc_path  # noqa: PLC0415
    return render(request, "settings.html", c=c, AUDIO_FORMATS=AUDIO_FORMATS, saved=saved, error=error,
                  ffmpeg_ok=ffmpeg_available(c), fpcalc=fpcalc_path(c.fpcalc_location),
                  usage=http.usage_report())


@app.post("/settings")
async def save_settings(request: Request):
    form = await request.form()
    current = asdict(cfg())
    line_lists = {"noise_words", "title_replacements"}  # one entry per line (textareas)
    for f in fields(Config):
        if f.name in ("anime_lookup", "music_db_lookup", "use_descriptions"):
            current[f.name] = form.get(f.name) == "on"
        elif f.name in form:
            val = str(form[f.name]).strip()
            if f.name == "categories":
                current[f.name] = [x.strip() for x in val.split(",") if x.strip()]
            elif f.name in line_lists:
                current[f.name] = [x.strip() for x in val.splitlines() if x.strip()]
            else:
                current[f.name] = val
    current["filename_templates"] = {
        cat: str(form.get(f"filename_template__{cat}", "")).strip()
        for cat in current.get("categories", []) if str(form.get(f"filename_template__{cat}", "")).strip()}
    new = Config(**current)
    errors = new.validate()
    if errors:
        return RedirectResponse(f"/settings?error={quote("; ".join(errors))}", status_code=303)
    old = cfg()
    save_config(new)
    if (old.folder_template, old.filename_template, old.filename_templates) != \
            (new.folder_template, new.filename_template, new.filename_templates):
        jobs.submit("rename", "Rename files to the new naming", job_rename_all)
    return RedirectResponse("/settings?saved=1", status_code=303)


# ---------------- utils ----------------

def _404():
    raise HTTPException(status_code=404)


def _back(track_id: int, error: str = "") -> RedirectResponse:
    from urllib.parse import quote
    url = f"/tracks/{track_id}" + (f"?error={quote(error)}" if error else "")
    return RedirectResponse(url, status_code=303)
