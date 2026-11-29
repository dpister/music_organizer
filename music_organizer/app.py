"""Music Organizer web UI. Run:  .venv\\Scripts\\python -m music_organizer"""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import asdict, fields
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

import yt_dlp
from fastapi import Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import or_
from sqlmodel import Session, select

from music_organizer.config import AUDIO_FORMATS, Config, get_data_dir, load_config, save_config
from music_organizer.db.models import EDITABLE_FIELDS, Job, Playlist, PlaylistEntry, Source, Track
from music_organizer.db.session import get_engine, get_session
from music_organizer.export.playlists import export_all
from music_organizer.importers.youtube_playlist import import_playlist, snapshot_source
from music_organizer.metadata.covers import normalize_cover, save_cover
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
    approve, check_track, mark_not_found, redetect_cover, remove_cover, unapprove, use_thumbnail,
)
from music_organizer.services.naming import redetect_track
from music_organizer.sources.download import download_track
from music_organizer.sources.ytdlp import base_opts, ffmpeg_available

HERE = Path(__file__).parent
SessionDep = Annotated[Session, Depends(get_session)]


@asynccontextmanager
async def lifespan(_app: FastAPI):
    get_engine()
    jobs.mark_interrupted_jobs()
    yield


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
            f"{r.tags_updated} files retagged. Folder view: {r.folder_view}")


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


def job_check_db(ctx: jobs.JobContext, track_ids: list[int]) -> str:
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
            status = check_track(s, track, c)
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
    return {
        "pending": bool(pending), "db_queued": "check" in pending, "cover_queued": "covers" in pending,
        "queued": "download" in pending,
        "t": track, "src": src, "file": f, "has_file": has_file, "filename": filename,
        "dead": src is not None and not src.alive, "playlists": playlist_names_for(session, track.id),
    }


def after_track_change(session: Session, track: Track) -> None:
    sync_track_file(session, track, cfg())
    session.commit()
    request_export()


# ---------------- library ----------------

STATUS_TABS = {
    "": ("All songs", lambda r: True),
    "review": ("Review", lambda r: r["t"].needs_review),
    "missing": ("Not downloaded", lambda r: not r["has_file"] and not r["dead"]),
    "dead": ("Video gone", lambda r: r["dead"]),
    "nodb": ("Not in database", lambda r: not r["t"].user_approved
             and (r["t"].db_status != "matched" or r["t"].db_dirty)),
    "nocover": ("Cover missing", lambda r: not r["t"].cover_path),
}


@app.get("/", response_class=HTMLResponse)
def library(request: Request, session: SessionDep, q: str = "", playlist: int | None = None, status: str = ""):
    c = cfg()
    if status == "check":  # old link
        status = "review"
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
    playlists = list(session.exec(select(Playlist).order_by(Playlist.name)))
    return render(request, "library.html", rows=rows, q=q, playlist=playlist, status=status, playlists=playlists,
                  tabs=tabs, back=request.url.query, labels=labels_found(session, c),
                  changed_count=len(changed_track_ids(session)),
                  ffmpeg_ok=ffmpeg_available(c))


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
    }


ROW_ACTIONS = ("approve", "unapprove", "db-search", "db-notfound", "cover-find", "cover-thumbnail", "cover-none")


@app.post("/tracks/{track_id}/act/{action}", response_class=HTMLResponse)
def row_action(request: Request, track_id: int, action: str, session: SessionDep):
    """The pipeline step menus (Song / Database / Cover) post here; returns the updated row."""
    track = session.get(Track, track_id) or _404()
    if action not in ROW_ACTIONS:
        _404()
    extra: dict = {}
    if action == "approve":
        approve(track)
    elif action == "unapprove":
        unapprove(track)
    elif action == "db-search":
        jobs.submit_tracks("check", f"Check {track.title}", job_check_db, [track_id])
    elif action == "db-notfound":
        mark_not_found(session, track)
    elif action == "cover-find":
        jobs.submit_tracks("covers", f"Cover for {track.title}", job_redetect_covers, [track_id], True)
    elif action == "cover-thumbnail":
        use_thumbnail(session, track)
    elif action == "cover-none":
        remove_cover(session, track)
    session.add(track)
    session.commit()
    if action in ("db-notfound", "cover-thumbnail", "cover-none"):
        after_track_change(session, track)  # re-embed the cover in the file
    return render(request, "_track_row.html", r={**track_view(session, cfg(), track), **extra})


@app.post("/tracks/{track_id}/download-row", response_class=HTMLResponse)
def row_download(request: Request, track_id: int, session: SessionDep):
    """Pipeline 'File' step: queue a download, show it as queued."""
    track = session.get(Track, track_id) or _404()
    jobs.submit_tracks("download", f"Download {track.title}", job_download, [track_id])
    return render(request, "_track_row.html", r=track_view(session, cfg(), track))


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
    return render(request, "_track_row.html", r=track_view(session, cfg(), track))


@app.get("/tracks/{track_id}/edit/{field}", response_class=HTMLResponse)
def edit_cell(request: Request, track_id: int, field: str, session: SessionDep):
    track = session.get(Track, track_id) or _404()
    if field not in EDITABLE_FIELDS:
        _404()
    return render(request, "_edit_cell.html", t=track, field=field, value=getattr(track, field))


@app.post("/tracks/{track_id}/field/{field}", response_class=HTMLResponse)
def save_cell(request: Request, track_id: int, field: str, session: SessionDep, value: Annotated[str, Form()] = ""):
    track = session.get(Track, track_id) or _404()
    try:
        set_field(session, track, field, value, origin="manual")
    except EditError as e:
        return render(request, "_edit_cell.html", t=track, field=field, value=value, error=str(e))
    after_track_change(session, track)
    return render(request, "_track_row.html", r=track_view(session, cfg(), track))


@app.post("/tracks/bulk")
def bulk_edit(session: SessionDep, action: Annotated[str, Form()], ids: Annotated[list[int], Form()] = [],
              playlist_id: Annotated[int | None, Form()] = None, back: Annotated[str, Form()] = "",
              value_title: Annotated[str, Form()] = "", value_artist: Annotated[str, Form()] = "",
              value_series: Annotated[str, Form()] = "", value_category: Annotated[str, Form()] = "",
              value_variant: Annotated[str, Form()] = "", value_year: Annotated[str, Form()] = ""):
    """Every button in the selection bar posts here with its own `action`:
    download | approve | redetect | add-playlist | remove-playlist:<id> | set:<field> (uses value_<field>)
    """
    values = dict(title=value_title, artist=value_artist, series=value_series, category=value_category,
                  variant=value_variant, year=value_year)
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
    if action in ("approve", "checked"):
        for t in tracks:
            approve(t)
            session.add(t)
        session.commit()
        return RedirectResponse(back_url, status_code=303)
    kind, _, arg = action.partition(":")
    if action == "add-playlist" and playlist_id:
        for t in tracks:
            add_to_playlist(session, playlist_id, t.id)
    elif kind == "remove-playlist" and arg.isdigit():
        for t in tracks:
            remove_from_playlist(session, int(arg), t.id)
    elif kind == "set":
        if arg not in EDITABLE_FIELDS:
            return RedirectResponse(back_url, status_code=303)
        try:
            for t in tracks:
                set_field(session, t, arg, values[arg], origin="manual")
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
    return render(request, "track.html", r=track_view(session, cfg(), track), sources=sources,
                  changes=history(session, track_id), playlists=playlists, member_ids=member_ids, error=error)


@app.post("/tracks/{track_id}/fields")
def save_fields(request: Request, track_id: int, session: SessionDep,
                title: Annotated[str, Form()], artist: Annotated[str, Form()] = "",
                series: Annotated[str, Form()] = "", category: Annotated[str, Form()] = "",
                variant: Annotated[str, Form()] = "original", year: Annotated[str, Form()] = ""):
    track = session.get(Track, track_id) or _404()
    try:
        for name, val in dict(title=title, artist=artist, series=series, category=category,
                              variant=variant, year=year).items():
            if val.strip() != getattr(track, name):
                set_field(session, track, name, val, origin="manual")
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
    approve(track) if value else unapprove(track)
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
    return render(request, "playlists.html", playlists=pls, counts=counts, error=error)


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
def playlist_download(playlist_id: int, session: SessionDep):
    pl = session.get(Playlist, playlist_id) or _404()
    c = cfg()
    ids = [t.id for _e, t in playlist_tracks(session, playlist_id)
           if not file_exists(c, audio_file_for(session, t.id))]
    if ids:
        jobs.submit_tracks("download", f"Download {len(ids)} missing from {pl.name}", job_download, ids)
    return RedirectResponse(f"/playlists/{playlist_id}", status_code=303)


# ---------------- import / export / jobs ----------------

@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request):
    return render(request, "import.html")


@app.post("/import")
def start_import(url: Annotated[str, Form()], name: Annotated[str, Form()] = ""):
    jobs.submit("import", f"Import {name or url}", job_import, url.strip(), name.strip())
    return RedirectResponse("/import", status_code=303)


@app.post("/export")
def start_export():
    jobs.submit("export", "Export playlists", job_export)
    return RedirectResponse("/playlists", status_code=303)


@app.get("/jobs", response_class=HTMLResponse)
def jobs_panel(request: Request, session: SessionDep):
    return render(request, "_jobs.html", jobs=jobs.recent_jobs(session))


# ---------------- settings ----------------

@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, saved: bool = False, error: str = ""):
    c = cfg()
    return render(request, "settings.html", c=c, AUDIO_FORMATS=AUDIO_FORMATS, saved=saved, error=error,
                  ffmpeg_ok=ffmpeg_available(c))


@app.post("/settings")
async def save_settings(request: Request):
    form = await request.form()
    current = asdict(cfg())
    line_lists = {"noise_words", "title_replacements"}  # one entry per line (textareas)
    for f in fields(Config):
        if f.name in ("anime_lookup", "music_db_lookup"):
            current[f.name] = form.get(f.name) == "on"
        elif f.name in form:
            val = str(form[f.name]).strip()
            if f.name == "categories":
                current[f.name] = [x.strip() for x in val.split(",") if x.strip()]
            elif f.name in line_lists:
                current[f.name] = [x.strip() for x in val.splitlines() if x.strip()]
            else:
                current[f.name] = val
    new = Config(**current)
    errors = new.validate()
    if errors:
        return RedirectResponse(f"/settings?error={quote("; ".join(errors))}", status_code=303)
    save_config(new)
    return RedirectResponse("/settings?saved=1", status_code=303)


# ---------------- utils ----------------

def _404():
    raise HTTPException(status_code=404)


def _back(track_id: int, error: str = "") -> RedirectResponse:
    from urllib.parse import quote
    url = f"/tracks/{track_id}" + (f"?error={quote(error)}" if error else "")
    return RedirectResponse(url, status_code=303)
