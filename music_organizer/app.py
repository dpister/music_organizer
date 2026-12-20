"""Music Organizer web UI. Run:  .venv\\Scripts\\python -m music_organizer"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import shutil
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, fields
from datetime import datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

import yt_dlp
from fastapi import Depends, FastAPI, Form, HTTPException, Request, UploadFile
from starlette.background import BackgroundTask
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from sqlmodel import Session, func, select

from music_organizer import install, procs, server
from music_organizer.config import (
    AUDIO_FORMATS, EXIT_RESTART, LIBRARY_DATA, Config, get_data_dir, is_set_up, load_config, local_dir, save_config,
)
from music_organizer.db.models import utcnow  # noqa: I001
from music_organizer.db.models import EDITABLE_FIELDS, Alias, AudioFile, ChangeLog, Job, Playlist, PlaylistEntry, Source, Track, Untracked
from music_organizer.db import session as db_session
from music_organizer.db.session import get_engine, get_session
from music_organizer.export.playlists import export_all
from music_organizer.importers.files import AlreadyThere, import_file
from music_organizer.importers.youtube_playlist import ImportReport, import_entry, import_playlist, snapshot_source
from music_organizer.metadata.covers import normalize_cover, save_cover
from music_organizer.metadata import http, musicdb
from music_organizer.metadata.artists import finalize, split_artists
from music_organizer.metadata.tagger import AUDIO_EXTENSIONS, render_relative_path
from music_organizer.metadata.title_parser import BUILTIN_NOISE, OLD_VARIANTS, VARIANT_LABELS, VARIANTS
from music_organizer.services import jobs, library_dir, search, tools, untracked, videos
from music_organizer.services.edits import EditError, history, set_field, set_lock, undo_change
from music_organizer.services.library import (
    PlaylistError, add_to_playlist, audio_file_for, create_playlist, delete_playlist, delete_song, file_exists,
    names_source, playlist_names_for, playlist_tracks, preferred_source, remove_from_playlist, reorder_playlist,
    rename_playlist, sync_track_file,
)
from music_organizer.services.matching import (
    approve, check_track, forget_wrong_entries, forget_wrong_entry, has_entry, judge_unjudged, mark_not_found, might_be_found_now,
    redetect_cover,
    remove_cover, remove_entry, unapprove, use_thumbnail,
)
from music_organizer.services import aliases as alias_service
from music_organizer.services.naming import (
    NAME_FIELDS, apply_playlist_category, last_log_id, log_net_changes, redetect_track, reset_field, restore,
    start_from_video, tidy_series_aliases,
)
from music_organizer.sources import youtube_account
from music_organizer.sources.download import DownloadError, download_track, usable_preview
from music_organizer.sources.ytdlp import (
    DEAD_STATES,
    base_opts,
    ffmpeg_available,
    has_cookies,
    read_video,
    search_url,
    set_video_state,
)

HERE = Path(__file__).parent
SessionDep = Annotated[Session, Depends(get_session)]


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if not is_set_up() or library_dir.in_use_warning:
        # the welcome page asks where the library is / the library is open on another computer: the database
        # is not touched (not even created) until that is settled; both end with a restart
        yield
        http.save_usage()
        return
    get_engine()
    jobs.mark_interrupted_jobs()
    for note in library_dir.take_notices():  # "Your data moved into the library", "The library moved"
        if not (note.get("job") and jobs.finish_job(note["job"], note["message"])):
            jobs.submit("notice", note["label"], lambda _ctx, msg=note["message"]: msg)
    with Session(get_engine()) as s:
        if tidy_series_aliases(s) | judge_unjudged(s):
            s.commit()
        todo = artist_cleanup_needed(s)
    if todo:
        jobs.submit_tracks("cleanup", f"Clean up artist names of {len(todo)} songs", job_artist_cleanup, todo)
    auto_check()
    yield
    http.save_usage()  # API call counts survive restarts


app = FastAPI(title="LibSync", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

# Pages that work before a library is chosen or while it is open on another computer.
_ALWAYS_OPEN = ("/static/", "/app/")


@app.middleware("http")
async def library_gate(request: Request, call_next):
    """No library chosen on this computer yet: every page leads to /welcome. The library is open on another
    computer: every page leads to /in-use. Neither opens the database."""
    path = request.url.path
    if path.startswith(_ALWAYS_OPEN):
        return await call_next(request)
    gate = "/welcome" if not is_set_up() else "/in-use" if library_dir.in_use_warning else None
    if gate is None or path == gate or path.startswith(gate + "/"):
        return await call_next(request)
    if path == "/jobs":
        return HTMLResponse("")  # the jobs panel stays empty
    return RedirectResponse(gate, status_code=303)
templates = Jinja2Templates(directory=HERE / "templates")
# One name (and emoji) per action, used by the state menus of a row, the Actions box and the song page alike.
# What each action does to the other states of a song: docs/song-states.md.
# One name and one icon per action, everywhere (buttons, menus, help texts): L.<action> is the button content
# (icon + name), N.<action> the plain name for titles and confirmations, I.<action> the icon alone (its name on hover). Icons: static/icons.svg (Lucide).
ACTIONS = {
    "db_accept": ("check", "Use found DB Entry"),
    "db_search": ("search", "Search Databases"),
    "db_own": ("plus", "Add own DB Entry"),
    "db_approve": ("circle-check", "Approve without DB Entry"),
    "db_unapprove": ("x", "Remove DB approval"),
    "db_remove": ("minus", "Remove DB Entry"),
    "db_wrong": ("ban", "Mark wrong DB Entry"),
    "db_forget": ("undo-2", "Forget wrong DB Entries"),
    "data_auto": ("wand-sparkles", "Fill in Data automatically"),
    "data_approve": ("circle-check", "Approve Data"),
    "data_unapprove": ("x", "Remove Data approval"),
    "cover_auto": ("wand-sparkles", "Automatic Cover"),
    "cover_thumbnail": ("square-play", "Use YouTube thumbnail"),
    "cover_upload": ("upload", "Upload my own Cover"),
    "cover_none": ("image-off", "No cover"),
    "download": ("download", "Download"),
    "video_check": ("refresh-cw", "Check Video"),
    "video_find": ("search", "Find another Upload"),
    "video_search": ("external-link", "Search on YouTube"),
    "video_add": ("link", "Add video link"),
    "video_use": ("check", "Use this Upload"),
    "video_next": ("search", "Find something else"),
    "source_wrong": ("ban", "Wrong song"),
    "source_forget": ("undo-2", "Forget"),
    "sources_forget": ("undo-2", "Forget wrong sources"),
    "reset_song": ("rotate-ccw", "Reset Song"),
    "song_delete": ("trash-2", "Delete Song"),
    "job_stop": ("square-filled", "Stop"),
    "job_dismiss": ("x", "Dismiss"),
    "jobs_clear": ("x", "Clear finished jobs"),
    "app_restart": ("rotate-cw", "Restart LibSync"),
    "app_quit": ("power", "Quit LibSync"),
    "jobs_hide": ("panel-right-close", "Hide the jobs panel"),
    "jobs_show": ("panel-right-open", "Show the jobs panel"),
    "actions_hide": ("chevron-up", "Hide the buttons"),
    "actions_show": ("chevron-down", "Show the buttons"),
    "library_open": ("folder-open", "Open another library"),
    "library_move": ("folder-input", "Move library here"),
    "shortcut_here": ("link", "Make a shortcut here"),
    "shortcut_remove": ("x", "Remove this shortcut"),
    "tool_download": ("download", "Download it"),
    "db_use_other": ("rotate-ccw", "Use the other one"),
    "db_keep_this": ("check", "Keep this one"),
    "library_new": ("plus", "Create a new, empty library"),
    "import_one": ("plus", "Import"),
    "import_back": ("undo-2", "Add back"),
    "import_selected": ("plus", "Import selected"),
    "untracked_delete": ("trash-2", "Delete"),
    "delete_selected": ("trash-2", "Delete selected"),
    "check_untracked": ("refresh-cw", "Check now"),
    "files_choose": ("upload", "Choose files"),
    "folder_choose": ("folder-open", "Choose a folder"),
    "youtube_sign_in": ("external-link", "Sign in with Google"),
    "youtube_sign_out": ("x", "Sign out"),
    "youtube_test": ("refresh-cw", "Test again"),
    "tool_update": ("refresh-cw", "Download the latest version"),
}
# What the confirmation window (templates/base.html) says before an action deletes something:
# title, text, note, the name of its button. C.<key> renders the attributes: <button … {{ C.cover_none }}>; a text of
# its own: {{ confirm("Title?", "Text", "Note", "OK") }}.
CONFIRMS = {
    "cover_none": ("Remove the cover?", "The song gets no cover at all, and a database search never adds one.",
                   "Automatic Cover brings back an official cover or the thumbnail, but not a cover you uploaded.", "Remove cover"),
    "cover_own": ("Replace your own cover?", "The cover you uploaded is deleted.", "", "Replace cover"),
}


def confirm_attrs(title: str, text: str = "", note: str = "", ok: str = "Delete") -> Markup:
    """The attributes that make a form or button ask first (the confirmation window in templates/base.html)."""
    return Markup('data-confirm="{}" data-confirm-text="{}" data-confirm-note="{}" data-confirm-ok="{}"').format(title, text, note, ok)


ICONS = HERE / "static" / "icons.svg"
ICONS_VERSION = int(ICONS.stat().st_mtime)  # browsers never use a stale cached copy


def icon(name: str, cls: str = "") -> Markup:
    """An icon from static/icons.svg, drawn in the text colour at the text size (CSS: svg.i)."""
    return Markup('<svg class="i{}" aria-hidden="true"><use href="/static/icons.svg?v={}#{}"></use></svg>').format(
        f" {cls}" if cls else "", ICONS_VERSION, name)


ACTION_NAMES = {key: name for key, (_icon, name) in ACTIONS.items()}
ACTION_LABELS = {key: icon(ic) + Markup(" ") + name for key, (ic, name) in ACTIONS.items()}
ACTION_ICONS = {key: icon(ic) for key, (ic, _name) in ACTIONS.items()}  # an icon-only button (its name on hover)
OWN_ENTRY_HELP = ("Paste the link of the song in a music database: a Deezer track, a MusicBrainz recording or an "
                  "Apple Music song. It is checked like a found entry: if it doesn't fit the video it is only "
                  "\"Unsure\" until you use it.")
templates.env.globals.update(BUILTIN_NOISE=[label for label, _pattern in BUILTIN_NOISE], VARIANTS=VARIANTS, VARIANT_LABELS=VARIANT_LABELS, EDITABLE_FIELDS=EDITABLE_FIELDS,
                             L=ACTION_LABELS, N=ACTION_NAMES, I=ACTION_ICONS, icon=icon,
                             C={key: confirm_attrs(*texts) for key, texts in CONFIRMS.items()}, confirm=confirm_attrs, OWN_ENTRY_HELP=OWN_ENTRY_HELP, entry_url=musicdb.entry_url,
                             has_entry=has_entry, running_job=jobs.running_label, can_restart=server.under_launcher,
                             # changes whenever style.css changes, so browsers never use a stale cached copy
                             asset_version=int((HERE / "static" / "style.css").stat().st_mtime))


def cfg() -> Config:
    return load_config()


def untracked_count() -> int:
    """The number at "Import" in the navigation bar: found by a check, not imported yet."""
    if not is_set_up() or library_dir.in_use_warning or db_session._engine is None:
        return 0
    with Session(get_engine()) as s:
        return untracked.count(s, cfg())


def ago(when: datetime) -> str:
    """'just now', '12 minutes ago', '3 days ago' (the database keeps UTC)."""
    minutes = int((utcnow() - when.replace(tzinfo=utcnow().tzinfo)).total_seconds() // 60)
    for size, unit in ((1440, "day"), (60, "hour"), (1, "minute")):
        if minutes >= size:
            n = minutes // size
            return f"{n} {unit}{'' if n == 1 else 's'} ago"
    return "just now"


templates.env.globals.update(untracked_count=untracked_count)
templates.env.filters["ago"] = ago


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    return templates.TemplateResponse(request, name, {"cfg": cfg(), "db_conflict": db_conflict(), **ctx})


def db_conflict() -> dict | None:
    """Two versions of the database (Syncthing): the banner on every page (base.html) compares them."""
    if not is_set_up() or library_dir.in_use_warning or db_session._engine is None:
        return None
    try:
        others = library_dir.db_conflicts()
    except OSError:
        return None
    if not others:
        return None
    db = get_data_dir() / library_dir.DB
    with Session(get_engine()) as s:
        songs = s.exec(select(func.count()).select_from(Track)).one()
    changed = datetime.fromtimestamp(max(p.stat().st_mtime for p in (db, db.with_name(db.name + "-wal"))
                                         if p.exists())).strftime("%d %b %Y, %H:%M")
    return {"songs": songs, "changed": changed, "others": others}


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
    return msg + after_import(r)


def after_import(r: ImportReport) -> str:
    """What follows every import: the new songs are looked up, the playlist files written. Returns a sentence."""
    msg = ""
    if r.dead_track_ids:  # gone before LibSync saw them: what they were (Wayback Machine), then the databases
        jobs.submit_tracks("videos", f"Check {len(r.dead_track_ids)} videos that are gone", job_check_videos,
                           r.dead_track_ids)
    new_alive = [t for t in r.new_track_ids if t not in set(r.dead_track_ids)]
    if new_alive and cfg().music_db_lookup:
        jobs.submit_tracks("check", f"Check {len(new_alive)} new songs against databases", job_check_db, new_alive)
        msg += " Checking the new songs against music databases next."
    if r.new_video_ids:
        jobs.submit_tracks("check", f"Look up {len(r.new_video_ids)} songs with their new video", job_after_pick,
                           r.new_video_ids)
    request_export()
    return msg


def auto_check() -> None:
    """At app start and when the Import page opens: the library folder, and the playlists not read for 6 hours.
    Quiet: not in the jobs panel; the number in the navigation bar and the list show what it found."""
    with _session() as s:
        waiting = s.exec(select(Job.id).where(Job.kind == "untracked", Job.status.in_(("queued", "running")))).first()
    if not waiting:
        jobs.submit("untracked", "Check files and YouTube playlists", job_check_untracked, True, quiet=True)


def job_check_untracked(ctx: jobs.JobContext, only_due: bool = False) -> str:
    """"Check now": the library folder, then the YouTube playlists, against the database. Imports nothing.
    only_due: only the playlists that weren't read lately (auto_check)."""
    c = cfg()
    with _session() as s:
        files, fixed = untracked.check_files(s, c, ctx.progress)
        r = untracked.check_playlists(s, c, ctx.progress, only_due)
        waiting = untracked.count(s, c)
    if fixed:
        request_export()
    msg = f"{waiting} untracked songs to import." if waiting else "Everything is in the library."
    if files:
        msg += f" {files} files in the library folder belong to no song."
    if fixed:
        msg += f" The video link in {fixed} files was corrected."
    if r.newly_dead:
        msg += f" Newly unavailable: {', '.join(r.newly_dead[:10])}."
    if r.unread:
        msg += " Couldn't read: " + " | ".join(r.unread[:5])
    return msg


def _import_all(ctx: jobs.JobContext, things: list[tuple], playlist_ids: list[int]) -> str:
    """Import [(name, its own playlists, do)] one by one; do(session, config, report, default category) makes the
    song. Each goes into its own playlists and the chosen ones; so does a song the library already has."""
    c, report, there, twins, failed, done = cfg(), ImportReport(), [], [], [], 0
    for i, (name, own_playlists, do) in enumerate(things, start=1):
        ctx.progress(i - 1, len(things), name)
        with _session() as s:
            into = [p for pid in dict.fromkeys([*own_playlists, *playlist_ids]) if (p := s.get(Playlist, pid))]
            try:
                try:
                    track = do(s, c, report, next((p.default_category for p in into if p.default_category), ""))
                    done += 1
                    twin = untracked.same_names(s, track) if track.id in report.new_track_ids else None
                    if twin is not None:
                        twins.append(f"{twin.artist} - {twin.title}".strip(" -"))
                except AlreadyThere as e:
                    track = e.track
                    there.append(str(e))
                for p in into:
                    add_to_playlist(s, p.id, track.id)
                s.commit()
            except Exception as e:  # noqa: BLE001 - the others go on
                s.rollback()
                logging.getLogger("libsync").warning("Import of %s failed", name, exc_info=True)
                failed.append(f"{name}: {str(e)[:120]}")
    ctx.progress(len(things), len(things), "")
    with _session() as s:  # (a song whose import failed half-way was rolled back)
        known = set(s.exec(select(Track.id)))
    report.new_track_ids = [t for t in report.new_track_ids if t in known]
    msg = f"Imported {done} of {len(things)}."
    if there:
        msg += f" {len(there)} already in the library with a file (not imported again): {', '.join(there[:8])}."
    if twins:
        msg += f" {len(twins)} may be in the library twice now (the same names): {', '.join(twins[:8])}."
    if failed:
        msg += " Failed: " + " | ".join(failed[:8])
    return msg + after_import(report)


def job_import_untracked(ctx: jobs.JobContext, row_ids: list[int], playlist_ids: list[int]) -> str:
    """"Import" on untracked songs: videos of your playlists and files in the library folder."""
    things = []
    with _session() as s:
        removed = {i.row.id: i.song.id for i in untracked.listed(s, cfg(), names=False) if i.what == "removed"}
        for row in s.exec(select(Untracked).where(Untracked.id.in_(row_ids)).order_by(Untracked.id)):
            if row.id in removed:  # only back into its playlists
                def do(s, c, report, category, track_id=removed[row.id]):
                    return s.get(Track, track_id)
            elif row.kind == "video":
                def do(s, c, report, category, entry=dict(row.entry)):
                    return import_entry(s, c, entry, report, category)
            else:
                def do(s, c, report, category, rel=row.key):
                    if not (c.library_path / rel).exists():
                        raise FileNotFoundError("the file is gone")
                    return import_file(s, c, c.library_path / rel, report, category, rel=rel)
            things.append((row.title or row.key, list(row.playlist_ids), do))
    msg = _import_all(ctx, things, playlist_ids)
    with _session() as s:  # an imported file leaves the list (it has its new name and place)
        c = cfg()
        waiting = {item.row.id for item in untracked.listed(s, c, names=False)}
        for row in s.exec(select(Untracked).where(Untracked.id.in_(row_ids), Untracked.kind == "file")):
            if row.id not in waiting or not (c.library_path / row.key).exists():
                s.delete(row)
        s.commit()
    return msg


def job_delete_untracked(ctx: jobs.JobContext, row_ids: list[int]) -> str:
    """"Delete" on untracked songs: videos out of their YouTube playlists, files into the Recycle Bin."""
    c, videos_, files, failed = cfg(), 0, 0, []
    read: dict[int, dict[str, list[str]]] = {}
    youtube_says = ""  # YouTube refused: it would refuse the other videos too
    for i, row_id in enumerate(row_ids, start=1):
        with _session() as s:
            item = next((x for x in untracked.listed(s, c, names=False) if x.row.id == row_id), None)
            if item is None:
                continue  # gone from the list meanwhile
            name = item.row.title or item.row.key
            ctx.progress(i - 1, len(row_ids), name)
            try:
                if item.row.kind == "file":
                    untracked.delete_file(s, c, item.row)
                elif youtube_says:
                    raise youtube_account.AccountError("not tried")
                else:
                    untracked.delete_video(s, c, item, read)
                s.commit()
                files, videos_ = files + (item.row.kind == "file"), videos_ + (item.row.kind == "video")
            except youtube_account.AccountError as e:
                s.rollback()
                youtube_says = youtube_says or str(e)
                failed.append(name if str(e) == "not tried" else f"{name}: {e}")
            except Exception as e:  # noqa: BLE001 - the others go on
                s.rollback()
                logging.getLogger("libsync").warning("%s couldn't be deleted", name, exc_info=True)
                failed.append(f"{name}: {str(e)[:120]}")
    ctx.progress(len(row_ids), len(row_ids), "")
    parts = [f"{videos_} video{'' if videos_ == 1 else 's'} removed from YouTube playlists."] if videos_ else []
    parts += [f"{files} file{'' if files == 1 else 's'} deleted."] if files else []
    if failed:
        parts.append(f"Not deleted ({len(failed)}): " + " | ".join(failed[:8]))
    return " ".join(parts) or "Nothing left to delete."


def job_import_files(ctx: jobs.JobContext, batch: str, playlist_ids: list[int]) -> str:
    """"Import" on files you picked: their copies (upload_file) are moved into the library."""
    folder = _batch_dir(batch)
    try:
        things = []
        for path in sorted(p for p in folder.glob("*/*") if p.is_file()):
            def do(s, c, report, category, path=path):
                return import_file(s, c, path, report, category)
            things.append((path.name, [], do))
        return _import_all(ctx, things, playlist_ids)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def run_check(s: Session, track: Track, c: Config, chosen: str = "", entry: musicdb.DbCandidate | None = None,
              yours: bool = True) -> str:
    """One database search of one song, with everything that goes with it: the names start from the video, the
    history gets one entry per changed field, and a database cover leaves with its entry. Returns the db_status."""
    # Start from what the video says (hints and locked fields stay), never from the last answer.
    first_log = last_log_id(s)
    had_entry = has_entry(track)
    entry_before = {f: getattr(track, f) for f in ("db_status", "db_source", "db_id", "db_url", "db_note",
                                                   "db_cover_url", "data_status", "data_note", "data_approved",
                                                   "needs_review", "db_dirty", "db_checked_at")}
    before = start_from_video(s, track, c)
    status = check_track(s, track, c, accept=chosen, own=entry)
    if yours and chosen and status == "matched" and track.db_id == chosen:
        track.data_approved = True  # you chose this entry: its names are yours too
    if status == "unavailable":
        restore(track, before)  # databases unreachable: keep the previous names (and cover)
        if had_entry:  # ... and the entry they came from: being offline changes nothing
            for f, v in entry_before.items():
                setattr(track, f, v)
    elif before["series"] and not track.series and http.is_down("anisongdb"):
        # the song search ('which anime is this song from?') was unreachable: keep the anime found before
        track.series, track.theme = before["series"], before["theme"]
    log_net_changes(s, track, before, first_log)
    if status != "unavailable":
        track.db_edited = False  # your edits have been searched with
    if status not in ("matched", "unavailable") and track.cover_source == "database":
        redetect_cover(s, track)  # the database cover belonged to the old match
    return status


def job_check_db(ctx: jobs.JobContext, track_ids: list[int], accept: bool = False, own: str = "") -> str:
    """accept: use the doubtful entry each song has ("Use found DB Entry"), as if it had matched.
    own: "<entry id>|<store country>" of the entry you gave ("Add own DB Entry"): only that entry is judged."""
    c = cfg()
    if not c.music_db_lookup:
        return "Database check is turned off in Settings."
    counts: dict[str, int] = {}
    unread: list[str] = []
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("check", tid, ctx):
            track = s.get(Track, tid)
            if track is None:
                continue
            ctx.progress(i - 1, len(track_ids), f"{track.artist} - {track.title}".strip(" -"))
            if track.user_approved and not own:
                # "Approve without DB Entry": no entry is wanted, a search does nothing (your own entry would)
                track.db_edited = False
                s.commit()
                counts["approved"] = counts.get("approved", 0) + 1
                continue
            chosen = track.db_id if accept and track.db_status == "doubt" else ""
            entry = None
            if own:
                own_id, _, country = own.partition("|")
                try:
                    entry = musicdb.fetch_entry(own_id, country or "US")
                except Exception as e:  # noqa: BLE001
                    unread.append(f"{own_id}: {str(e)[:120]}")
                    continue
                if entry is None:
                    unread.append(f"{own_id}: the database has no such entry")
                    continue
                # your entry replaces whatever the song had: an approval without entry, a "wrong" mark on it
                track.user_approved = False
                track.db_rejected = [x for x in (track.db_rejected or []) if x != entry.id]
            elif chosen:
                try:  # exactly that entry, read by its id (a new search might not find it again)
                    entry = musicdb.fetch_entry(chosen, track.db_source.rpartition(" ")[2]
                                                if track.db_source.startswith("iTunes ") else "US")
                except Exception:  # noqa: BLE001 - unreachable: the search below may still find it
                    entry = None
            status = run_check(s, track, c, chosen, entry)
            counts[status] = counts.get(status, 0) + 1
            sync_track_file(s, track, c)
            s.commit()
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    if unread:
        return "Couldn't read the database entry: " + " | ".join(unread[:5])
    return (f"Checked {len(track_ids)}: {counts.get('matched', 0)} found in a database, "
            f"{counts.get('doubt', 0)} found but unsure (see note), "
            f"{counts.get('not_found', 0)} not found, {counts.get('unavailable', 0)} databases unreachable"
            + (f", {counts['approved']} skipped (approved without DB entry)." if counts.get("approved") else "."))


def job_covers(ctx: jobs.JobContext, track_ids: list[int], what: str) -> str:
    """Bulk cover actions. what: auto ("Automatic Cover") | thumbnail ("Use YouTube thumbnail")."""
    c = cfg()
    done = 0
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("covers", tid, ctx):
            track = s.get(Track, tid)
            if track is None:
                continue
            ctx.progress(i - 1, len(track_ids), track.title)
            if what == "auto":
                done += redetect_cover(s, track, force=True) != "none"
            else:
                done += bool(use_thumbnail(s, track))
            sync_track_file(s, track, c)
            s.commit()
    ctx.progress(len(track_ids), len(track_ids), "")
    return f"{done} of {len(track_ids)} songs got their cover."


def fill_data(s: Session, track: Track, c: Config) -> str:
    """"Fill in Data automatically": the names as the app itself would write them. With a database entry: the
    entry's names (the entry is read again by its id; nothing is searched). Without one: what an import of the
    video gives. Your hints are overwritten, locked fields stay. Returns '' or why nothing was done."""
    entry = None
    if track.db_id:
        try:
            entry = musicdb.fetch_entry(track.db_id, track.db_source.rpartition(" ")[2]
                                        if track.db_source.startswith("iTunes ") else "US")
        except Exception as e:  # noqa: BLE001
            return f"{track.title}: the database entry couldn't be read ({str(e)[:80]})"
        if entry is None:
            return f"{track.title}: {track.db_source or 'the database'} no longer has the entry"
    names_before = {f: getattr(track, f) for f in NAME_FIELDS}
    edited = track.db_edited
    if track.is_hinted("year"):
        track.year = ""  # the entry's year, if it has one
    track.hinted_fields = []
    track.db_edited = False
    if entry is not None:
        note, matched = track.db_note, track.db_status == "matched"
        status = run_check(s, track, c, track.db_id if matched else "", entry, yours=False)
        if matched and status == "matched":
            track.db_note = note  # the same entry as before: how it was found still holds
    else:
        first = last_log_id(s)
        before = start_from_video(s, track, c, force=True)
        log_net_changes(s, track, before, first)
        if any(getattr(track, f) != names_before[f] for f in NAME_FIELDS):
            track.data_approved = False  # the approval was for other names
        if edited and track.db_status == "not_found" and not track.db_stale:
            track.db_dirty = False  # "Check DB" was for your edit; the names are what the last search used again
    s.add(track)
    return ""


def job_fill_data(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    c = cfg()
    problems = []
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("check", tid, ctx):
            track = s.get(Track, tid)
            if track is None:
                continue
            ctx.progress(i - 1, len(track_ids), track.title)
            problem = fill_data(s, track, c)
            if problem:
                problems.append(problem)
                s.rollback()
                continue
            sync_track_file(s, track, c)
            s.commit()
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    return (f"Filled in the data of {len(track_ids) - len(problems)} songs automatically."
            + (" Not done: " + " | ".join(problems[:5]) if problems else ""))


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
    """Songs you edited by hand (a hint or a lock on title, artist, series, Info or variant) since their last
    database check. Not: songs that were never checked, or whose entry you removed (select those and search)."""
    return list(session.exec(select(Track.id).where(Track.db_edited == True)))  # noqa: E712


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


def job_check_videos(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    """"Check Video": ask YouTube about each song's uploads (one call each). A video that is gone and was never seen
    alive gets its details from the Wayback Machine, and the song its names from them."""
    c = cfg()
    counts: dict[str, int] = {}
    no_answer = 0
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("videos", tid, ctx):
            track = s.get(Track, tid)
            if track is None:
                continue
            ctx.progress(i - 1, len(track_ids), track.title)
            for src in s.exec(select(Source).where(Source.track_id == tid, Source.rejected == False,  # noqa: E712
                                                   Source.suggested == False)):  # noqa: E712
                state = videos.check_video(s, src, c)
                if state is None:
                    no_answer += 1
                elif src.id == track.preferred_source_id or len(track_ids) == 1:
                    label = videos.video_label(src)
                    counts[label] = counts.get(label, 0) + 1
                if state in DEAD_STATES and not src.title:
                    ctx.progress(i - 1, len(track_ids), f"{track.title}: gone; what it was, from the Wayback Machine…")
                    try:
                        found = videos.recover_from_archive(s, src)
                    except http.ProviderDown:
                        found = False
                    if found and videos.is_placeholder(track):
                        s.commit()
                        ctx.progress(i - 1, len(track_ids), f"{src.title}: searching the databases for its names…")
                        if c.music_db_lookup:
                            run_check(s, track, c)  # names from the recovered title, then the databases
                        else:
                            first_log = last_log_id(s)
                            before = start_from_video(s, track, c)
                            log_net_changes(s, track, before, first_log)
                        sync_track_file(s, track, c)
            if videos.dead_now(s, track):
                track.needs_review = True
                s.add(track)
            s.commit()
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    msg = f"Checked {len(track_ids)} songs: " + ", ".join(f"{n} {label}" for label, n in sorted(counts.items()))
    if no_answer:
        msg += f". YouTube gave no answer for {no_answer} (try again later)"
    return msg + "."


_found_note: dict[int, str] = {}  # track id -> what its last search for uploads said (the upload window shows it)


def job_find_uploads(ctx: jobs.JobContext, track_ids: list[int], auto: bool = True) -> str:
    """"Find another Upload" for many songs (Actions box): search YouTube for each song; the same sound as its file
    is used at once. auto=False (the upload window): everything found waits for you."""
    c = cfg()
    results = []
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("videos", tid, ctx):
            track = s.get(Track, tid)
            if track is None:
                continue
            ctx.progress(i - 1, len(track_ids), track.title)
            before = track.preferred_source_id
            try:
                what = videos.find_uploads(s, track, c, auto)
                if track.preferred_source_id != before:  # the same sound: used at once, then as on import
                    ctx.progress(i - 1, len(track_ids), f"{track.title}: searching the databases, cover…")
                    refresh_after_pick(s, track, c)
            except http.LimitReached:
                results.append("YouTube's daily budget is used up: try again tomorrow")
                break
            except yt_dlp.utils.DownloadError as e:
                what = f"YouTube search failed: {str(e)[:120]}"
            _found_note[tid] = what
            s.commit()
            after_track_change(s, track)
            results.append(f"{track.title}: {what}")
    ctx.progress(len(track_ids), len(track_ids), "")
    return " | ".join(results[:8])


def job_download(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    c = cfg()
    ok, failed = 0, []
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("download", tid, ctx):
            track = s.get(Track, tid)
            ctx.progress(i - 1, len(track_ids), f"{track.artist} - {track.title}")
            try:
                download_track(s, track, c)
                if c.acoustid_api_key.strip() and might_be_found_now(s, track):
                    s.commit()  # "Not in DB" by its name: the next search can listen to the file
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
    suggested = videos.suggestions(session, track)
    # Not in a database (and not approved by you) / no cover (and you didn't choose "no cover").
    no_db = not track.user_approved and (track.db_status != "matched" or track.db_dirty)
    no_cover = not track.cover_path and track.cover_source != "none"
    data_conflict = track.data_conflict
    return {
        "no_db": no_db, "no_cover": no_cover, "data_conflict": data_conflict,
        "needs_fixing": dead or src is None or no_db or no_cover or data_conflict,
        "pending": bool(pending), "db_queued": "check" in pending, "cover_queued": "covers" in pending,
        "queued": "download" in pending, "video_queued": "videos" in pending,
        # the Video part: its label (Video, Video gone, Blocked here, Members only, 18+), other uploads found
        "video": videos.video_label(src), "age": src is not None and src.video_state == "age",
        "cookies": has_cookies(c) and tools.deno_path() is not None,  # an 18+ video can be downloaded
        "cookies_set": has_cookies(c), "deno": tools.deno_path() is not None,
        "suggested": suggested,
        "search_url": search_url((videos.search_queries(session, track) or [track.title])[0])
        if src is None or not videos.usable(src) else "",
        "replacement": src is not None and src.replacement,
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
    if playlist:
        stmt = stmt.join(PlaylistEntry, PlaylistEntry.track_id == Track.id).where(PlaylistEntry.playlist_id == playlist)
        stmt = stmt.order_by(PlaylistEntry.position)
    else:
        stmt = stmt.order_by(Track.category, Track.series, Track.artist, Track.title)
    if q.strip():  # not only exact spellings, best matches first (services/search.py)
        tracks = search.filter_tracks(session, q, list(session.exec(stmt)))[:3000]
    else:
        tracks = session.exec(stmt.limit(3000))
    all_rows = [track_view(session, c, t) for t in tracks]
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
                  tools=tools.status(c), tool_job=tool_job_running())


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


ROW_ACTIONS = ("approve", "unapprove", "db-search", "db-accept", "db-own", "db-remove", "db-notfound", "db-forget",
               "cover-auto", "cover-thumbnail", "cover-none", "data-auto", "data-approve", "data-unapprove", "reveal",
               "video-check", "video-add")


def _names_from_video(session: Session, track: Track) -> None:
    """Automatic names back to what the video says (hints and locked fields stay), as one history entry per field."""
    first = last_log_id(session)
    before = start_from_video(session, track, cfg())
    log_net_changes(session, track, before, first)


def _forget_year(session: Session, track: Track) -> None:
    """The year only ever comes from a database entry (or from you): it leaves with the entry."""
    if track.year and not track.is_locked("year") and not track.is_hinted("year"):
        set_field(session, track, "year", "", origin="reset")


def reject_entry(session: Session, track: Track) -> None:
    """"Mark wrong DB Entry": the found entry is wrong. It is never matched again, and the names it gave go back to
    what the video says (hints and locked fields stay)."""
    mark_not_found(session, track)
    _names_from_video(session, track)
    _forget_year(session, track)


def drop_entry(session: Session, track: Track) -> None:
    """"Remove DB Entry": the same, but the entry isn't marked as wrong; the song is unchecked again."""
    remove_entry(session, track)
    _names_from_video(session, track)
    _forget_year(session, track)


def approve_song(session: Session, track: Track) -> None:
    """"Approve without DB Entry": an entry the song has is removed first, like "Remove DB Entry"."""
    if has_entry(track):
        drop_entry(session, track)
    approve(track)
    session.add(track)


def reset_song(session: Session, track: Track) -> None:
    """"Reset Song": as if it had just been imported and never checked. The imported video, no uploads found or
    added since, no database entry, no "wrong" marks, no hints, locks or approvals; names from the video, cover =
    the video's thumbnail (also instead of your own). The History stays (the change of video is in it)."""
    track.locked = False
    track.locked_fields, track.hinted_fields, track.db_rejected = [], [], []
    videos.reset_uploads(session, track)  # the imported video again; uploads found or added since are forgotten
    session.flush()
    remove_entry(session, track)
    _names_from_video(session, track)
    _forget_year(session, track)
    redetect_cover(session, track, force=True)
    session.add(track)


def job_reset(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    """"Reset Song". In the background: the video's names may need the anime databases."""
    c = cfg()
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("redetect", tid, ctx):
            track = s.get(Track, tid)
            if track is None:
                continue
            ctx.progress(i - 1, len(track_ids), track.title)
            reset_song(s, track)
            sync_track_file(s, track, c)
            s.commit()
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    return (f"Reset {len(track_ids)} songs: no database entry, names and cover from the video. "
            "Search the databases to find their names again.")


def job_delete(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    """"Delete Song" for songs other jobs still work on: it waits for its turn behind them."""
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("delete", tid, ctx):
            track = s.get(Track, tid)
            if track is None:
                continue
            ctx.progress(i - 1, len(track_ids), track.title)
            delete_song(s, track)
            s.commit()
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    return f"Deleted {len(track_ids)} song{'' if len(track_ids) == 1 else 's'} from the library."


def delete_songs(session: Session, tracks: list[Track]) -> None:
    """"Delete Song": at once, but a song a job still works on when that is done."""
    busy = [t.id for t in tracks if jobs.pending_for(t.id)]
    for t in tracks:
        if t.id not in busy:
            delete_song(session, t)
    session.commit()
    if busy:
        jobs.submit_tracks("delete", f"Delete {len(busy)} song{'' if len(busy) == 1 else 's'}", job_delete, busy)
    request_export()


def submit_own_entry(track: Track, link: str) -> str:
    """Queue the check of an entry you gave by its link. Returns an error message, '' if queued."""
    entry_id, country = musicdb.entry_from_link(link)
    if not entry_id:
        return ("That isn't a link to one song in a music database. Use a Deezer track link "
                "(deezer.com/track/…), a MusicBrainz recording link (musicbrainz.org/recording/…) or an Apple Music "
                "song link (music.apple.com/…?i=…).")
    jobs.submit_tracks("check", f"Check your entry for {track.title}", job_check_db, [track.id], False,
                       f"{entry_id}|{country}")
    return ""


def reveal_in_explorer(path: Path) -> None:
    """Open the file browser with this file selected."""
    if sys.platform == "win32":
        procs.popen(["explorer", f"/select,{path}"])
    elif sys.platform == "darwin":
        procs.popen(["open", "-R", str(path)])
    else:
        procs.popen(["xdg-open", str(path.parent)])


@app.post("/tracks/{track_id}/act/{action}", response_class=HTMLResponse)
def row_action(request: Request, track_id: int, action: str, session: SessionDep):
    """The state menus of a row (Database / Data / Cover / File) post here; returns the updated row."""
    track = session.get(Track, track_id) or _404()
    if action not in ROW_ACTIONS:
        _404()
    extra: dict = {}
    headers: dict = {}
    if action == "approve":
        approve_song(session, track)
    elif action == "unapprove":
        unapprove(track)
    elif action == "data-approve":
        track.data_approved = True
    elif action == "data-unapprove":
        track.data_approved = False
    elif action == "data-auto":
        jobs.submit_tracks("check", f"Fill in the data of {track.title}", job_fill_data, [track_id])
    elif action == "cover-auto":
        redetect_cover(session, track, force=True)
    elif action == "db-own":
        error = submit_own_entry(track, unquote(request.headers.get("HX-Prompt", "")))
        if error:  # shown by the page (library.html listens for it)
            headers["HX-Trigger"] = json.dumps({"app-alert": error})
    elif action == "db-remove":
        drop_entry(session, track)
    elif action == "video-check":
        jobs.submit_tracks("videos", f"Check the video of {track.title}", job_check_videos, [track_id])
    elif action == "video-add":
        error = add_upload(session, track, unquote(request.headers.get("HX-Prompt", "")))
        if error:
            headers["HX-Trigger"] = json.dumps({"app-alert": error})
        else:
            after_track_change(session, track)
    elif action == "db-forget":
        forget_wrong_entries(session, track)
    elif action == "reveal":
        f = audio_file_for(session, track.id)
        if file_exists(cfg(), f):
            from music_organizer.services.library import absolute_path  # noqa: PLC0415
            reveal_in_explorer(absolute_path(cfg(), f))
        return Response(status_code=204)
    elif action == "db-search":
        if not track.user_approved:  # approved without DB entry: a search does nothing
            jobs.submit_tracks("check", f"Check {track.title}", job_check_db, [track_id])
    elif action == "db-accept":
        jobs.submit_tracks("check", f"Use the entry for {track.title}", job_check_db, [track_id], True)
    elif action == "db-notfound":
        reject_entry(session, track)
    elif action == "cover-thumbnail":
        use_thumbnail(session, track)
    elif action == "cover-none":
        remove_cover(session, track)
    session.add(track)
    session.commit()
    if action in ("approve", "db-notfound", "db-remove", "cover-auto", "cover-thumbnail", "cover-none"):
        after_track_change(session, track)  # rename / re-embed the cover in the file
    response = render_row(request, session, track, **extra)
    response.headers.update(headers)
    return response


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
    if not track.user_approved:  # approved without DB entry: a search does nothing
        jobs.submit_tracks("check", f"Check {track.title}", job_check_db, [track_id])
    return _back(track_id)


SONG_ACTIONS = {"video-check", "accept", "remove", "wrong", "forget", "fill-data", "reset-song", "cover-auto", "cover-thumbnail",
                "cover-none"}


@app.post("/tracks/{track_id}/forget-entry")
def detail_forget_entry(track_id: int, session: SessionDep, entry: Annotated[str, Form()]):
    """Song page: one wrong DB entry may be found again."""
    track = session.get(Track, track_id) or _404()
    forget_wrong_entry(session, track, entry)
    after_track_change(session, track)
    return _back(track_id)


@app.post("/tracks/{track_id}/do/{action}")
def detail_action(track_id: int, action: str, session: SessionDep):
    """The buttons of the song page that have no route of their own (same actions as the row menus)."""
    track = session.get(Track, track_id) or _404()
    if action not in SONG_ACTIONS:
        _404()
    if action == "accept":
        if track.db_status == "doubt" and track.db_id:
            jobs.submit_tracks("check", f"Use the entry for {track.title}", job_check_db, [track_id], True)
        return _back(track_id)
    if action == "fill-data":
        jobs.submit_tracks("check", f"Fill in the data of {track.title}", job_fill_data, [track_id])
        return _back(track_id)
    if action == "video-check":
        jobs.submit_tracks("videos", f"Check the video of {track.title}", job_check_videos, [track_id])
        return _back(track_id)
    if action == "remove" and has_entry(track):
        drop_entry(session, track)
    elif action == "wrong" and has_entry(track):
        reject_entry(session, track)
    elif action == "forget":
        forget_wrong_entries(session, track)
    elif action == "reset-song":
        reset_song(session, track)
    elif action == "cover-auto":
        redetect_cover(session, track, force=True)
    elif action == "cover-thumbnail":
        use_thumbnail(session, track)
    elif action == "cover-none":
        remove_cover(session, track)
    session.add(track)
    after_track_change(session, track)
    return _back(track_id)


@app.post("/tracks/{track_id}/own-entry")
def detail_own_entry(track_id: int, session: SessionDep, link: Annotated[str, Form()] = ""):
    track = session.get(Track, track_id) or _404()
    return _back(track_id, submit_own_entry(track, link))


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
              value_theme: Annotated[str, Form()] = "", db_link: Annotated[str, Form()] = ""):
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
        ids_ = [t.id for t in tracks if not t.user_approved]  # approved without DB entry: a search does nothing
        if ids_:
            jobs.submit_tracks("check", f"Check {len(ids_)} songs against databases", job_check_db, ids_)
        return RedirectResponse(back_url, status_code=303)
    if action in ("cover-auto", "cover-thumbnail"):
        jobs.submit_tracks("covers", f"Covers of {len(tracks)} songs", job_covers, [t.id for t in tracks],
                           action.partition("-")[2])
        return RedirectResponse(back_url, status_code=303)
    if action == "cover-none":
        for t in tracks:
            remove_cover(session, t)
        session.commit()
        for t in tracks:
            sync_track_file(session, t, cfg())
        session.commit()
        return RedirectResponse(back_url, status_code=303)
    if action == "download":
        jobs.submit_tracks("download", f"Download {len(tracks)} songs", job_download, [t.id for t in tracks])
        return RedirectResponse(back_url, status_code=303)
    if action == "check-videos":
        jobs.submit_tracks("videos", f"Check the videos of {len(tracks)} songs", job_check_videos,
                           [t.id for t in tracks])
        return RedirectResponse(back_url, status_code=303)
    if action == "find-uploads":
        jobs.submit_tracks("videos", f"Find other uploads of {len(tracks)} songs", job_find_uploads,
                           [t.id for t in tracks])
        return RedirectResponse(back_url, status_code=303)
    if action == "redetect":
        jobs.submit_tracks("redetect", f"Re-detect names of {len(tracks)} songs", job_redetect, [t.id for t in tracks])
        return RedirectResponse(back_url, status_code=303)
    if action == "accept":  # bulk "Use found DB Entry" (songs with a doubtful one)
        ids_ = [t.id for t in tracks if t.db_status == "doubt" and t.db_id]
        if ids_:
            jobs.submit_tracks("check", f"Use the found DB entry of {len(ids_)} songs", job_check_db, ids_, True)
        return RedirectResponse(back_url, status_code=303)
    if action == "own-entry":  # one entry is one song: the page only sends it with a single song selected
        if len(tracks) == 1:
            submit_own_entry(tracks[0], db_link)
        return RedirectResponse(back_url, status_code=303)
    if action in ("reset", "remove-entry"):  # bulk "Mark wrong DB Entry" / "Remove DB Entry" (songs that have one)
        tracks = [t for t in tracks if has_entry(t)]
        for t in tracks:
            (reject_entry if action == "reset" else drop_entry)(session, t)
        session.commit()
        for t in tracks:
            sync_track_file(session, t, cfg())
        session.commit()
        request_export()
        return RedirectResponse(back_url, status_code=303)
    if action == "reset-song":
        jobs.submit_tracks("redetect", f"Reset {len(tracks)} songs", job_reset, [t.id for t in tracks])
        return RedirectResponse(back_url, status_code=303)
    if action == "delete-song":
        delete_songs(session, tracks)
        return RedirectResponse(back_url, status_code=303)
    if action == "fill-data":
        jobs.submit_tracks("check", f"Fill in the data of {len(tracks)} songs", job_fill_data,
                           [t.id for t in tracks])
        return RedirectResponse(back_url, status_code=303)
    if action == "forget-rejections":  # entries marked as wrong may be found again
        for t in tracks:
            forget_wrong_entries(session, t)
        session.commit()
        return RedirectResponse(back_url, status_code=303)
    if action in ("approve-data", "unapprove-data"):
        for t in tracks:
            if action == "unapprove-data":
                t.data_approved = False
            elif t.data_conflict:  # only where there is something to approve (the Data state is orange)
                t.data_approved = True
            session.add(t)
        session.commit()
        return RedirectResponse(back_url, status_code=303)
    if action == "unapprove":
        for t in tracks:
            if t.user_approved:
                unapprove(t)
                session.add(t)
        session.commit()
        return RedirectResponse(back_url, status_code=303)
    if action in ("approve", "checked"):
        for t in tracks:
            approve_song(session, t)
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

@app.post("/tracks/{track_id}/delete")
def track_delete(track_id: int, session: SessionDep, back: Annotated[str, Form()] = ""):
    """Delete Song on the song page: back to the library as you left it (its query)."""
    delete_songs(session, [session.get(Track, track_id) or _404()])
    return RedirectResponse("/" + (f"?{back}" if back else ""), status_code=303)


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
                  wrong_sources=videos.wrong_sources(session, track),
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


@app.get("/tracks/{track_id}/entry-preview", response_class=HTMLResponse)
def entry_preview(track_id: int, session: SessionDep, entry: str):
    """What a database entry of this song is, in words. Entries from before previews were kept are read from the
    database once (song page, as it opens); nothing is shown if the database can't be asked."""
    track = session.get(Track, track_id) or _404()
    text = (track.db_previews or {}).get(entry, "")
    if not text and cfg().music_db_lookup and entry in {track.db_id, *(track.db_rejected or [])}:
        try:
            found = musicdb.fetch_entry(entry)
        except Exception:  # unreachable, daily limit reached: try again at the next visit
            found = None
        if found:
            text = musicdb.preview(found)
            track.db_previews = {**(track.db_previews or {}), entry: text}
            session.add(track)
            session.commit()
    return HTMLResponse(html.escape(text))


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
    approve_song(session, track) if value else unapprove(track)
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
    change = session.get(ChangeLog, change_id)
    try:
        track = undo_change(session, change_id)
    except EditError as e:
        return _back(track_id, str(e))
    after_track_change(session, track)
    if change is not None and change.field == "video":  # the video before is back: look the song up with it
        jobs.submit_tracks("check", f"Look up {track.title} with its video", job_after_pick, [track.id])
    return _back(track_id)


@app.post("/tracks/{track_id}/download")
def download(track_id: int, session: SessionDep):
    track = session.get(Track, track_id) or _404()
    jobs.submit_tracks("download", f"Download {track.title}", job_download, [track_id])
    return _back(track_id)


def add_upload(session: Session, track: Track, url: str) -> str:
    """"Add another Upload": read the link, make it the song's video. Returns an error message, "" if done."""
    url = url.strip()
    if not url:
        return "Paste the link of a YouTube video (or SoundCloud, Bandcamp)."
    try:
        info, state, reason = read_video(url, cfg())
    except Exception as e:  # noqa: BLE001 - not a video link, no connection
        return f"Couldn't read that link: {str(e)[:200]}"
    if info is None:
        return f"That video can't be used: {reason}" if state else "YouTube gave no answer about that video: try again later."
    platform = (info.get("extractor_key") or "web").lower()
    ext_id = str(info.get("id"))
    existing = session.exec(select(Source).where(Source.platform == platform, Source.external_id == ext_id)).first()
    if existing and existing.track_id != track.id:
        return f"That upload already belongs to another song (#{existing.track_id})"
    src = existing or Source(track_id=track.id, platform=platform, external_id=ext_id,
                             url=info.get("webpage_url") or url, origin="link")
    snapshot_source(src, info)
    set_video_state(src, state, reason)
    session.add(src)
    session.flush()
    _use_upload(session, track, src)
    session.commit()
    return ""


def _use_upload(session: Session, track: Track, src: Source) -> None:
    """Another upload becomes the song's video (you chose it). Then, as for a newly imported song: the databases
    are searched and the automatic cover follows (job_after_pick)."""
    if not videos.use_upload(session, track, src):
        return
    if not src.replacement:
        might_be_found_now(session, track)  # another video: other names to search with
    session.commit()
    jobs.submit_tracks("check", f"Look up {track.title} with its new video", job_after_pick, [track.id])


def refresh_after_pick(s: Session, track: Track, c: Config) -> None:
    """What a new song gets on import, for a song that got another video: a database search (the names start from
    the song's own video, so a replacement leaves them as they were) and the automatic cover (the entry's, else
    the new video's thumbnail; a cover you chose stays)."""
    if c.music_db_lookup and not track.user_approved:
        run_check(s, track, c)
    if not track.cover_path or track.cover_source in ("", "youtube"):
        redetect_cover(s, track)
    s.commit()
    sync_track_file(s, track, c)
    s.commit()
    # its audio is already here from the upload window: the song's file is made from it (no second download)
    if not file_exists(c, audio_file_for(s, track.id)) and usable_preview(preferred_source(s, track), c):
        try:
            download_track(s, track, c)
            request_export()
        except DownloadError as e:
            logging.getLogger("libsync").warning("Song %s: the kept audio couldn't be used: %s", track.id, e)


def job_after_pick(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    c = cfg()
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("check", tid, ctx):
            track = s.get(Track, tid)
            if track is None:
                continue
            ctx.progress(i - 1, len(track_ids), track.title)
            refresh_after_pick(s, track, c)
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    return f"Looked up {len(track_ids)} songs with their new video: database search and cover."


@app.post("/tracks/{track_id}/sources")
def add_source(track_id: int, session: SessionDep, url: Annotated[str, Form()]):
    track = session.get(Track, track_id) or _404()
    error = add_upload(session, track, url)
    if not error:
        after_track_change(session, track)
    return _back(track_id, error)


# ---------------- the upload window ("Find another Upload") ----------------
# One upload at a time, the best first, with a preview: Use this Upload, or Find something else (it is marked as
# not this song and the next one is shown; when none is left, YouTube is searched again).

def picker_view(request: Request, session: Session, track: Track, error: str = "") -> HTMLResponse:
    found = videos.suggestions(session, track)
    searching = "videos" in jobs.pending_for(track.id)
    own = names_source(session, track)
    c = cfg()
    return render(request, "_picker.html", t=track, best=found[0] if found else None, more=len(found) - 1,
                  searching=searching and not found, own=own, current=preferred_source(session, track),
                  length=videos.reference_length(session, track, c), note=_found_note.get(track.id, ""),
                  error=error, search_url=search_url((videos.search_queries(session, track) or [track.title])[0]))


def _search_uploads(track: Track) -> None:
    if "videos" not in jobs.pending_for(track.id):
        _found_note.pop(track.id, None)
        jobs.submit_tracks("videos", f"Find another upload of {track.title}", job_find_uploads, [track.id], False)


@app.post("/tracks/{track_id}/picker", response_class=HTMLResponse)
def picker_open(request: Request, track_id: int, session: SessionDep):
    """Find another Upload: the window opens with the best upload found so far; none yet: YouTube is searched."""
    track = session.get(Track, track_id) or _404()
    if not videos.suggestions(session, track):
        _search_uploads(track)
    return picker_view(request, session, track)


@app.get("/tracks/{track_id}/picker", response_class=HTMLResponse)
def picker_state(request: Request, track_id: int, session: SessionDep):
    """Asked every 2 s while the search runs."""
    return picker_view(request, session, session.get(Track, track_id) or _404())


@app.post("/tracks/{track_id}/picker/{source_id}/{action}", response_class=HTMLResponse)
def picker_action(request: Request, track_id: int, source_id: int, action: str, session: SessionDep):
    track = session.get(Track, track_id) or _404()
    src = session.get(Source, source_id)
    if src is None or src.track_id != track_id:
        _404()
    if action == "use":  # then the page reloads: the song is looked up with its new video (job_after_pick)
        _use_upload(session, track, src)
        after_track_change(session, track)
        return HTMLResponse("", headers={"HX-Refresh": "true"})
    if action == "next":  # Find something else: never suggested again ("Wrong sources" on the song page)
        src.rejected = True
        session.add(src)
        session.commit()
        if not videos.suggestions(session, track):
            _search_uploads(track)
    return picker_view(request, session, track)


@app.get("/tracks/{track_id}/picker/{source_id}/audio")
def picker_audio(track_id: int, source_id: int, session: SessionDep):
    """The preview in the upload window: the upload's audio (kept from the sound comparison, else fetched now)."""
    src = session.get(Source, source_id)
    if src is None or src.track_id != track_id:
        _404()
    try:
        path = videos.fetch_preview(src, cfg())
    except Exception as e:  # noqa: BLE001 - gone, blocked, no connection: the window says so
        return Response(f"No preview: {str(e)[:200]}", status_code=404, media_type="text/plain")
    kind = {".m4a": "audio/mp4", ".mp4": "audio/mp4", ".webm": "audio/webm", ".opus": "audio/ogg",
            ".mp3": "audio/mpeg"}.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(path, media_type=kind)


@app.post("/tracks/{track_id}/picker-link", response_class=HTMLResponse)
def picker_link(request: Request, track_id: int, session: SessionDep, url: Annotated[str, Form()] = ""):
    """Add video link, in the upload window when nothing fits."""
    track = session.get(Track, track_id) or _404()
    error = add_upload(session, track, url)
    if error:
        return picker_view(request, session, track, error)
    after_track_change(session, track)
    return HTMLResponse("", headers={"HX-Refresh": "true"})


@app.post("/tracks/{track_id}/forget-wrong-sources")
def forget_wrong_sources(track_id: int, session: SessionDep):
    track = session.get(Track, track_id) or _404()
    for src in videos.wrong_sources(session, track):
        videos.forget_wrong(session, src)
    session.commit()
    after_track_change(session, track)
    return _back(track_id)


@app.post("/tracks/{track_id}/sources/{source_id}/{action}")
def source_action(track_id: int, source_id: int, action: str, session: SessionDep):
    track = session.get(Track, track_id) or _404()
    src = session.get(Source, source_id)
    if src is None or src.track_id != track_id:
        _404()
    if action == "prefer":
        _use_upload(session, track, src)
    elif action == "reject":
        src.rejected = True
        if track.preferred_source_id == src.id:
            track.preferred_source_id = None
            might_be_found_now(session, track)  # another video: other names to search with
    elif action == "forget":  # "Forget" a wrong mark (the Wrong sources list)
        videos.forget_wrong(session, src)
        session.commit()
        after_track_change(session, track)
        return _back(track_id)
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


@app.post("/tracks/bulk-cover")
async def bulk_cover(session: SessionDep, image: UploadFile, ids: Annotated[list[int], Form()] = []):
    """Actions box "Upload my own Cover": one image for every selected song."""
    try:
        jpeg = normalize_cover(await image.read())
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "That file isn't an image I can read"}, status_code=400)
    tracks = [t for t in (session.get(Track, i) for i in ids) if t]
    for t in tracks:
        t.cover_path = save_cover(get_data_dir(), t.id, jpeg)
        t.cover_source = "manual"
        t.updated_at = utcnow()
        session.add(t)
    session.commit()
    for t in tracks:
        sync_track_file(session, t, cfg())
    session.commit()
    return JSONResponse({"songs": len(tracks)})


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


@app.post("/playlists/{playlist_id}/order")
def playlist_order(playlist_id: int, session: SessionDep, ids: Annotated[list[int], Form()]):
    """The order after dragging a song on the playlist page."""
    session.get(Playlist, playlist_id) or _404()
    reorder_playlist(session, playlist_id, ids)
    session.commit()
    request_export()
    return JSONResponse({"ok": True})


@app.post("/playlists/{playlist_id}/tracks/{track_id}/{action}")
def playlist_track_action(playlist_id: int, track_id: int, action: str, session: SessionDep):
    if action == "remove":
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

def _pending(session: Session, *kinds: str) -> bool:
    return session.exec(select(Job.id).where(Job.kind.in_(kinds), Job.status.in_(("queued", "running")))
                        ).first() is not None


def untracked_view(session: Session) -> dict:
    """What templates/_untracked.html shows."""
    # before the list: a job that ends in between is asked about once more
    importing, checking = _pending(session, "import"), _pending(session, "untracked")
    deleting = _pending(session, "delete-untracked")
    last = session.exec(select(Job.finished_at).where(Job.kind == "untracked", Job.status == "done")
                        .order_by(Job.id.desc())).first()
    playlists = list(session.exec(select(Playlist).order_by(Playlist.name)))
    read = [p.checked_at for p in playlists if p.origin_url]
    items = untracked.listed(session, cfg())
    return {"videos": [i for i in items if i.row.kind == "video"], "files": [i for i in items if i.row.kind == "file"],
            "importing": importing, "checking": checking, "deleting": deleting,
            "signed_in": youtube_account.account(cfg()) is not None, "files_checked": last, "playlists": playlists,
            "from_youtube": bool(read), "videos_checked": min(read) if read and all(read) else None}


@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request, session: SessionDep):
    auto_check()
    return render(request, "import.html", AUDIO_EXTENSIONS=AUDIO_EXTENSIONS, **untracked_view(session))


@app.get("/import/untracked", response_class=HTMLResponse)
def import_untracked_list(request: Request, session: SessionDep):
    """Asked every two seconds while a check or an import runs: the new list once it is done."""
    if _pending(session, "import", "untracked", "delete-untracked"):
        return Response(status_code=204)
    return render(request, "_untracked.html", **untracked_view(session))


@app.post("/import/check", response_class=HTMLResponse)
def import_check(request: Request, session: SessionDep):
    if not session.exec(select(Job.id).where(Job.kind == "untracked", Job.status.in_(("queued", "running")),
                                             Job.dismissed == False)).first():  # noqa: E712 - an automatic one reads less
        jobs.submit("untracked", "Check files and YouTube playlists", job_check_untracked)
    return render(request, "_untracked.html", **untracked_view(session))


def _chosen_playlists(session: Session, playlist_ids: list[int], new_playlist: str) -> list[int]:
    """The ticked playlists and the one typed in (made if there is none with that name)."""
    ids = list(playlist_ids)
    if new_playlist.strip():
        ids.append(untracked.playlist_named(session, new_playlist).id)
        session.commit()
    return ids


@app.post("/import/untracked", response_class=HTMLResponse)
def import_untracked(request: Request, session: SessionDep, ids: Annotated[list[int], Form()] = [],
                     only: Annotated[int | None, Form()] = None, playlist_ids: Annotated[list[int], Form()] = [],
                     new_playlist: Annotated[str, Form()] = ""):
    """Import one untracked song (its button: `only`) or the ticked ones."""
    can = {i.row.id for i in untracked.listed(session, cfg(), names=False) if i.can_import}  # (not a song's second file)
    chosen = [i for i in ([only] if only else ids) if i in can]
    if chosen:
        jobs.submit("import", f"Import {len(chosen)} untracked song{'' if len(chosen) == 1 else 's'}",
                    job_import_untracked, chosen, _chosen_playlists(session, playlist_ids, new_playlist))
    return render(request, "_untracked.html", **untracked_view(session))


@app.post("/import/untracked/delete", response_class=HTMLResponse)
def delete_untracked(request: Request, session: SessionDep, ids: Annotated[list[int], Form()] = [],
                     only: Annotated[int | None, Form()] = None):
    """Delete one untracked song (its button: `only`) or the ticked ones: a file, or a video in a YouTube playlist."""
    chosen = [only] if only else ids
    if chosen:
        jobs.submit("delete-untracked", f"Delete {len(chosen)} untracked song{'' if len(chosen) == 1 else 's'}",
                    job_delete_untracked, chosen)
    return render(request, "_untracked.html", **untracked_view(session))


def _batch_dir(batch: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{16}", batch):
        raise HTTPException(400, "Not an import")
    return local_dir() / "staging" / "import" / batch


@app.post("/import/upload")
async def upload_file(request: Request, batch: str, n: int, name: str):
    """One file you picked (the request's body), kept on this computer until the import runs. The page sends them
    one by one, so a folder of any size works."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    if not name.lower().endswith(AUDIO_EXTENSIONS):
        raise HTTPException(400, "Not an mp3, m4a or opus file")
    folder = _batch_dir(batch)
    if not folder.exists():  # leftovers of an import that was never finished
        for old in folder.parent.glob("*"):
            if time.time() - old.stat().st_mtime > 86400:
                shutil.rmtree(old, ignore_errors=True)
    target = folder / f"{n:06d}" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as out:
        async for chunk in request.stream():
            out.write(chunk)
    return JSONResponse({"ok": True})


@app.post("/import/files")
def import_files(session: SessionDep, batch: Annotated[str, Form()], playlist_ids: Annotated[list[int], Form()] = [],
                 new_playlist: Annotated[str, Form()] = ""):
    """The picked files are all here: import them."""
    count = sum(1 for p in _batch_dir(batch).glob("*/*") if p.is_file())
    if count:
        jobs.submit("import", f"Import {count} file{'' if count == 1 else 's'}", job_import_files, batch,
                    _chosen_playlists(session, playlist_ids, new_playlist))
    return RedirectResponse("/import", status_code=303)


@app.post("/import")
def start_import(url: Annotated[str, Form()], name: Annotated[str, Form()] = ""):
    jobs.submit("import", f"Import {name or url}", job_import, url.strip(), name.strip())
    return RedirectResponse("/import", status_code=303)


@app.post("/export")
def start_export():
    jobs.submit("export", "Refresh playlists", job_export)
    return RedirectResponse("/playlists", status_code=303)


@app.get("/jobs", response_class=HTMLResponse)
def jobs_panel(request: Request, session: SessionDep):
    return render(request, "_jobs.html", jobs=jobs.recent_jobs(session), stopping=jobs.stopping)


@app.post("/jobs/{job_id}/dismiss", response_class=HTMLResponse)
def dismiss_job(request: Request, job_id: int, session: SessionDep):
    """✕ on a finished job: it leaves the jobs panel."""
    jobs.dismiss(session, job_id)
    return jobs_panel(request, session)


@app.post("/jobs/clear", response_class=HTMLResponse)
def clear_jobs(request: Request, session: SessionDep):
    """Clear: every finished job leaves the jobs panel."""
    jobs.dismiss(session)
    return jobs_panel(request, session)


@app.post("/jobs/{job_id}/stop", response_class=HTMLResponse)
def stop_job(request: Request, job_id: int, session: SessionDep):
    """✕ Stop: a running job stops after the song it is on (that song stays as it was); a queued one never starts."""
    jobs.cancel(job_id)
    return jobs_panel(request, session)


# ---------------- the app itself: health, Quit, Restart ----------------

@app.get("/app/health")
def app_health():
    """For the launcher (is LibSync running? is a job running: closing the window, the tray's tooltip) and the
    Restart page (is the new server up?). Opens the database only while a job runs."""
    job = None
    if (now := jobs.running()) is not None:
        with _session() as s:
            row = s.get(Job, now[0])
        job = {"label": now[1], "progress": row.progress if row else 0, "total": row.total if row else 0}
    return {"app": "LibSync", "pid": os.getpid(), "job": job}


def _restart_into(request: Request, back: str = "/") -> HTMLResponse:
    """A library change takes effect at the next start (the database is opened once per run): restart now."""
    if not server.under_launcher():
        return HTMLResponse("<p>Done. Start LibSync again to open the library.</p>")
    return templates.TemplateResponse(request, "app_closed.html",
                                      {"restart": True, "old_pid": os.getpid(), "back": back},
                                      background=BackgroundTask(server.request_exit, EXIT_RESTART))


@app.get("/welcome", response_class=HTMLResponse)
def welcome_page(request: Request, problem: str = "", folder: str = "", ask_new: bool = False):
    """First start on this computer: where is the library? ask_new: that folder has no library yet."""
    from music_organizer.metadata.fingerprint import fpcalc_path  # noqa: PLC0415
    c = cfg()
    folder = folder or c.library_root
    return render(request, "welcome.html", problem=problem, folder=folder,
                  new_library=library_dir.new_library_question(Path(folder)) if ask_new else None,
                  ffmpeg_ok=ffmpeg_available(c), fpcalc=fpcalc_path(c.fpcalc_location))


@app.post("/welcome", response_class=HTMLResponse)
def welcome_choose(request: Request, folder: Annotated[str, Form()], new: Annotated[str, Form()] = ""):
    path = Path(folder.strip().strip('"'))
    choice = library_dir.welcome_choice(path)
    if choice not in ("existing", "new"):
        return RedirectResponse("/welcome?" + urlencode({"problem": choice, "folder": folder}), status_code=303)
    if choice == "new" and new != "yes":  # no .libsync\library.db there: ask before starting an empty library
        return welcome_page(request, folder=str(path), ask_new=True)
    library_dir.set_library_root(path)
    if not server.under_launcher():  # nothing was opened yet: the new place is used from now on
        return RedirectResponse("/", status_code=303)
    return _restart_into(request)


@app.get("/in-use", response_class=HTMLResponse)
def in_use_page(request: Request):
    return render(request, "in_use.html", other=library_dir.in_use_warning, folder=cfg().library_root)


@app.post("/in-use/open-anyway", response_class=HTMLResponse)
def in_use_open_anyway(request: Request):
    """Open the library although another computer has it open (e.g. it crashed without saying goodbye)."""
    library_dir.claim()
    if not server.under_launcher():
        library_dir.in_use_warning = None
        return RedirectResponse("/", status_code=303)
    return _restart_into(request)


@app.post("/library/open", response_class=HTMLResponse)
def library_open(request: Request, folder: Annotated[str, Form()], new: Annotated[str, Form()] = ""):
    """📂 Open another library: a folder with a .libsync (switch to it) or any other (a new library there, after
    asking)."""
    path = Path(folder.strip().strip('"'))
    choice = library_dir.welcome_choice(path)
    if choice in ("existing", "new") and path.resolve() == cfg().library_path.resolve():
        choice = "That is the library that is open now."
    if choice not in ("existing", "new"):
        return RedirectResponse("/settings?" + urlencode({"problem": choice}), status_code=303)
    if choice == "new" and new != "yes":
        return RedirectResponse("/settings?" + urlencode({"ask_new": str(path)}), status_code=303)
    library_dir.set_library_root(path)
    return _restart_into(request)


@app.post("/library/db-keep")
def library_db_keep(request: Request, name: Annotated[str, Form()]):
    """Two versions of the database: keep the one in use; the other goes to .libsync\backups."""
    try:
        library_dir.keep_current_db(name)
    except (library_dir.MoveError, OSError) as e:
        raise HTTPException(400, str(e)) from e
    return RedirectResponse(_back_path(request), status_code=303)


@app.post("/library/db-use", response_class=HTMLResponse)
def library_db_use(request: Request, name: Annotated[str, Form()]):
    """Two versions of the database: use the other one. It can't be swapped while open: LibSync restarts and
    swaps them before it opens the database (library_dir.finish_swap)."""
    try:
        library_dir.request_swap(name)
    except library_dir.MoveError as e:
        raise HTTPException(400, str(e)) from e
    return _restart_into(request, _back_path(request))


def job_move_library(ctx: jobs.JobContext, new: str) -> str:
    old = cfg().library_path
    n = library_dir.copy_library(old, Path(new), get_data_dir() / "library.db", ctx.progress, job=ctx.job_id)
    if server.request_exit(EXIT_RESTART):
        return f"Copied {n} files to {new}. LibSync restarts to open the library there and removes the old copy."
    return f"Copied {n} files to {new}. Start LibSync again: it opens the library there and removes the old copy."


@app.post("/library/move")
def library_move(folder: Annotated[str, Form()]):
    """🚚 Move library: everything in the library folder is copied to an empty folder, then LibSync restarts
    there and removes the old copy (services/library_dir.copy_library / finish_move)."""
    new = Path(folder.strip().strip('"'))
    problem = library_dir.check_new_place(cfg().library_path, new)
    if problem:
        return RedirectResponse("/settings?" + urlencode({"problem": problem}), status_code=303)
    jobs.submit("move", f"Move the library to {new}", job_move_library, str(new))
    return RedirectResponse("/settings", status_code=303)


@app.post("/app/shortcuts")
def app_shortcuts(action: Annotated[str, Form()], folder: Annotated[str, Form()] = "",
                  link: Annotated[str, Form()] = ""):
    """Settings → This computer → Shortcuts (music_organizer/install.py; setup.bat makes the desktop and Start
    menu ones). here: one in the folder typed or chosen; remove_one: one LibSync made (never another file)."""
    try:
        if action == "remove_one":
            gone = install.remove_shortcuts(Path(link))
            note = f"Removed {gone[0]}." if gone else "That shortcut was already gone."
        elif action == "here":
            if not folder.strip().strip('"'):
                raise install.InstallError("type or choose a folder first")
            note = "Shortcut made: " + str(install.create_shortcuts(Path(folder.strip().strip('"')))[0]) + "."
        else:
            raise HTTPException(400, "Unknown action")
    except (install.InstallError, OSError) as e:
        note = f"The shortcut could not be changed: {e}"
    return RedirectResponse("/settings?" + urlencode({"tab": "computer", "shortcut_note": note}), status_code=303)


@app.post("/app/open-folder")
def app_open_folder(which: Annotated[str, Form()]):
    """The "Open" buttons on the Settings page: a folder in Explorer."""
    folders = {"library": cfg().library_path, "data": get_data_dir(), "computer": local_dir(),
               "logs": local_dir() / "logs"}
    folder = folders.get(which)
    if folder is None or not folder.exists():
        raise HTTPException(404, "No such folder")
    procs.popen(["explorer", str(folder)])
    return Response(status_code=204)


def tool_job_running() -> str | None:
    """The tool being downloaded now or waiting for its turn (its button then says so instead of starting a
    second download)."""
    with Session(get_engine()) as s:
        labels = set(s.exec(select(Job.label).where(Job.kind == "tool", Job.status.in_(("queued", "running")))))
    return next((name for name in tools.TOOLS if f"Download {name}" in labels), None)


@app.get("/app/tool-wait")
def app_tool_wait(name: str = ""):
    """Asked every few seconds by "Downloading…": nothing while the download runs, then the page reloads (so it
    shows the program as found, or the button again after a failure; the jobs panel says why)."""
    if tool_job_running() == name:
        return Response(status_code=204)
    return Response(status_code=200, headers={"HX-Refresh": "true"})


@app.post("/app/hide-fpcalc-banner")
def app_hide_fpcalc_banner(request: Request):
    """"Don't show again" on the fpcalc line of the library's banner (optional program; Settings still offers it)."""
    c = cfg()
    c.fpcalc_banner_hidden = True
    save_config(c)
    return RedirectResponse(_back_path(request), status_code=303)


@app.post("/app/download-tool")
def app_download_tool(request: Request, name: Annotated[str, Form()]):
    """Download ffmpeg / fpcalc into this computer's tools folder (services/tools.py); progress in the jobs panel."""
    if name not in tools.TOOLS:
        raise HTTPException(404, "No such program")
    if tool_job_running() != name:
        jobs.submit("tool", f"Download {name}", tools.job_download, name)
    return RedirectResponse(_back_path(request), status_code=303)


def _back_path(request: Request) -> str:
    """The page a Quit/Restart form was on (path + query of this app only)."""
    ref = urlsplit(request.headers.get("referer", ""))
    return (ref.path or "/") + (f"?{ref.query}" if ref.query else "")


@app.post("/app/quit", response_class=HTMLResponse)
def app_quit(request: Request):
    """⏻ Quit: the running job stops after the song it is on; the server ends once this page is sent."""
    return templates.TemplateResponse(request, "app_closed.html", {"restart": False},
                                      background=BackgroundTask(server.request_exit, 0))


@app.post("/app/restart", response_class=HTMLResponse)
def app_restart(request: Request):
    """⟳ Restart: the launcher starts the server again; the page waits for it and goes back to where you were."""
    if not server.under_launcher():
        raise HTTPException(400, "LibSync was not started by its launcher (python -m music_organizer): "
                                 "it can quit, not restart.")
    return templates.TemplateResponse(request, "app_closed.html",
                                      {"restart": True, "old_pid": os.getpid(), "back": _back_path(request)},
                                      background=BackgroundTask(server.request_exit, EXIT_RESTART))


# ---------------- alternative names ----------------

@app.get("/names", response_class=HTMLResponse)
def names_page(request: Request, session: SessionDep, kind: str = "artist", q: str = "", ask: str = "",
               ask_name: str = "", ask_how: str = "spelling"):
    kept, forbidden = alias_service.corrections(session)
    if kind == "corrections":  # what you took apart or removed, with a way back
        return render(request, "names.html", kind=kind, q="", kinds=alias_service.KINDS, kept=kept,
                      forbidden=forbidden, corrections_count=len(kept) + len(forbidden))
    stmt = select(Alias).where(Alias.kind == kind)
    rows = list(session.exec(stmt.order_by(Alias.canonical, Alias.name)))
    if q.strip():  # not only exact spellings, best matches first (services/search.py)
        scored = [(search.score(q, [a.canonical, a.name]), a) for a in rows]
        rows = [a for s, a in sorted(scored, key=lambda x: -x[0]) if s]
    groups: dict[str, list[Alias]] = {}
    for a in rows[:5000]:
        groups.setdefault(a.canonical, []).append(a)
    hints = [] if q.strip() else alias_service.hints(session, kind)
    # A name that already belongs to another group ("Change spelling", "is also called"): asked first
    other = alias_service.other_group(session, kind, ask, ask_name) if ask and ask_name else None
    if other and ask_how != "spelling":  # its library name: the groups merge; another of its names: only it moves
        ask_how = "merge" if alias_service.key(other) == alias_service.key(ask_name) else "move"
    merge_ask = {"canon": ask, "name": ask_name.strip(), "other": other, "how": ask_how,
                 "names": alias_service.names(session, kind, other)[1:]} if other else None
    library_names = sorted({a.canonical for a in rows})
    return render(request, "names.html", kind=kind, q=q, groups=groups, kinds=alias_service.KINDS, hints=hints,
                  library_names=library_names, corrections_count=len(kept) + len(forbidden), merge_ask=merge_ask)


def _back_to_names(request: Request, kind: str, **ask: str) -> RedirectResponse:
    """Back to the Names page as it was: the same tab and search. ask: a question to show there."""
    ref = urlsplit(request.headers.get("referer", ""))
    query = [(k, v) for k, v in parse_qsl(ref.query) if not k.startswith("ask")] if ref.path == "/names" else []
    return RedirectResponse("/names?" + urlencode([*(query or [("kind", kind)]), *ask.items()]), status_code=303)


@app.post("/names")
def names_add(request: Request, session: SessionDep, kind: Annotated[str, Form()], canonical: Annotated[str, Form()],
              name: Annotated[str, Form()], confirmed: Annotated[str, Form()] = ""):
    """"X is also called Y". A Y that belongs to another group is asked about first (`confirmed`): the library
    name of that group merges the two, another of its names moves alone."""
    canonical, name = canonical.strip(), name.strip()
    if kind in alias_service.KINDS and canonical and name:
        other = alias_service.other_group(session, kind, canonical, name)
        if other and not confirmed:
            return _back_to_names(request, kind, ask=canonical, ask_name=name, ask_how="add")
        if other and alias_service.key(other) == alias_service.key(name):
            _names_changed(session, alias_service.merge(session, kind, other, canonical))
            return _back_to_names(request, kind)
        if other:
            for a in session.exec(select(Alias).where(Alias.kind == kind,
                                                      Alias.name_key == alias_service.key(name))):
                session.delete(a)
            session.flush()
        alias_service.add(session, kind, canonical, [name], "manual")
        session.commit()
    return _back_to_names(request, kind)


def _names_changed(session: Session, changed: list | None) -> None:
    """Songs renamed from the Names page: their files and the playlists follow."""
    session.commit()
    for t in changed or []:
        sync_track_file(session, t, cfg())
    session.commit()
    if changed:
        request_export()


@app.post("/names/spelling")
def names_spelling(request: Request, session: SessionDep, kind: Annotated[str, Form()], canonical: Annotated[str, Form()],
                   name: Annotated[str, Form()], confirmed: Annotated[str, Form()] = ""):
    """"Change spelling": the library name is written this way from now on (another name is added and chosen).
    A name that belongs to another group would merge the two: the page asks first (`confirmed`)."""
    if kind in alias_service.KINDS:
        if not confirmed and alias_service.other_group(session, kind, canonical, name):
            return _back_to_names(request, kind, ask=canonical, ask_name=name)
        _names_changed(session, alias_service.respell(session, kind, canonical, name))
    return _back_to_names(request, kind)


@app.post("/names/allow")
def names_allow(request: Request, session: SessionDep, kind: Annotated[str, Form()], one: Annotated[str, Form()],
                other: Annotated[str, Form()]):
    """My corrections tab: forget a "not the same" / a removed name."""
    if kind in alias_service.KINDS:
        alias_service.allow(session, kind, one, other)
        session.commit()
    return _back_to_names(request, kind)


@app.post("/names/{alias_id}/prefer")
def names_prefer(request: Request, alias_id: int, session: SessionDep, kind: Annotated[str, Form()] = "artist"):
    """★: use this name as the library name; songs using the group's names switch to it."""
    _names_changed(session, alias_service.prefer(session, alias_id))
    return _back_to_names(request, kind)


@app.post("/names/{alias_id}/delete")
def names_delete(request: Request, alias_id: int, session: SessionDep, kind: Annotated[str, Form()] = "artist"):
    """✕: forget the name; it is not added to this group automatically again."""
    alias_service.remove(session, alias_id)
    session.commit()
    return _back_to_names(request, kind)


@app.post("/names/merge")
def names_merge(request: Request, session: SessionDep, kind: Annotated[str, Form()], source: Annotated[str, Form()],
                target: Annotated[str, Form()]):
    """"Merge into": two groups are the same artist / song / anime. The songs of the merged group switch to the
    library name of the other."""
    _names_changed(session, alias_service.merge(session, kind, source.strip(), target.strip())
                   if kind in alias_service.KINDS else None)
    return _back_to_names(request, kind)


@app.post("/names/forget")
def names_forget(request: Request, session: SessionDep, kind: Annotated[str, Form()], canonical: Annotated[str, Form()]):
    """✕ on a library name: forget the whole group. No song changes."""
    if kind in alias_service.KINDS:
        alias_service.remove_group(session, kind, canonical)
        session.commit()
    return _back_to_names(request, kind)


@app.post("/names/different")
def names_different(request: Request, session: SessionDep, kind: Annotated[str, Form()], one: Annotated[str, Form()],
                    other: Annotated[str, Form()]):
    """"Not the same" on a hint: never joined automatically, never suggested again."""
    if kind in alias_service.KINDS:
        alias_service.not_same(session, kind, one, other)
        session.commit()
    return _back_to_names(request, kind)


@app.post("/names/{alias_id}/split")
def names_split(request: Request, alias_id: int, session: SessionDep, kind: Annotated[str, Form()] = "artist"):
    """⤴: the name is somebody / something else. It becomes its own library name; the songs that got the group's
    name through it are searched again (their names start from the video)."""
    ids_ = alias_service.split(session, alias_id)
    session.commit()
    if ids_:
        jobs.submit_tracks("check", f"Check {len(ids_)} songs against databases", job_check_db, ids_)
    return _back_to_names(request, kind)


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
            if t.variant not in VARIANTS:  # no longer a variant: "acoustic" is Instrumental now, "8d" nothing
                t.variant = OLD_VARIANTS.get(t.variant, "original")
                t.db_dirty = True
            artist, title = finalize(t.artist, t.title, t.variant)
            if title != t.title and not t.is_locked("title"):
                set_field(s, t, "title", title, origin="cleanup")
            if artist != t.artist:  # format-only change: applied even to hand-edited artists
                if t.is_locked("artist"):  # still locked; not an edit by you, nothing to check again
                    from music_organizer.db.models import ChangeLog  # noqa: PLC0415
                    s.add(ChangeLog(track_id=t.id, field="artist", old_value=t.artist, new_value=artist,
                                    origin="cleanup"))
                    t.artist = artist
                    s.add(t)
                else:
                    set_field(s, t, "artist", artist, origin="cleanup")
            sync_track_file(s, t, c)
            s.commit()
    request_export()
    return f"Cleaned up {len(track_ids)} artist fields (comma lists, featured artists and remixers added)."


# ---------------- settings ----------------

# ---------------- your YouTube account (Settings → This computer) ----------------

def _imported_playlists(session: Session) -> list[tuple[str, str]]:
    return [(p.name, p.origin_url) for p in session.exec(select(Playlist).where(Playlist.origin_url != ""))]


@app.get("/app/youtube/connect")
def youtube_connect():
    """Opens in your browser (Google refuses its sign-in page inside an app window) and leads to Google."""
    try:
        return RedirectResponse(youtube_account.auth_url(cfg()), status_code=303)
    except youtube_account.AccountError as e:
        return _browser_note("Not yet", str(e))


@app.get("/app/youtube/callback", response_class=HTMLResponse)
def youtube_callback(code: str = "", state: str = "", error: str = ""):
    """Google sends your browser back here."""
    try:
        who = youtube_account.finish(cfg(), code, state, error)
        with _session() as s:
            who = youtube_account.refresh_account(cfg(), _imported_playlists(s))
    except youtube_account.AccountError as e:
        return _browser_note("The sign-in didn't work", str(e))
    if who["problem"]:
        return _browser_note("Signed in, but something is missing", who["problem"])
    return _browser_note("Signed in", f"LibSync can now change the playlists of {who['channel']}.")


def _browser_note(title: str, text: str) -> HTMLResponse:
    return HTMLResponse(templates.get_template("youtube_note.html").render(title=title, text=text))


@app.get("/app/youtube/status", response_class=HTMLResponse)
def youtube_status(request: Request):
    return render(request, "_youtube_account.html", account=youtube_account.account(cfg()))


@app.post("/app/youtube/test", response_class=HTMLResponse)
def youtube_test(request: Request):
    """"Test again": ask YouTube who is signed in and which imported playlists are theirs."""
    try:
        with _session() as s:
            youtube_account.refresh_account(cfg(), _imported_playlists(s))
    except youtube_account.AccountError:
        pass  # signed out meanwhile: the status says so
    return youtube_status(request)


@app.post("/app/youtube/disconnect")
def youtube_disconnect():
    youtube_account.disconnect(cfg())
    return RedirectResponse("/settings?tab=computer", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, problem: str = "", tab: str = "library", shortcut_note: str = "",
                  ask_new: str = ""):
    """Two tabs: This library (saved in .libsync) and This computer (saved in %LOCALAPPDATA%\\LibSync)."""
    c = cfg()
    return render(request, "settings.html", c=c, AUDIO_FORMATS=AUDIO_FORMATS, tools=tools.status(c),
                  tool_job=tool_job_running(), problem=problem, account=youtube_account.account(c),
                  ENABLE_API=youtube_account.ENABLE_API,
                  data_dir=get_data_dir(), library_data=LIBRARY_DATA, computer_dir=local_dir(), shortcuts=install.made(),
                  shortcut_note=shortcut_note, tab="computer" if tab == "computer" and not (problem or ask_new) else "library",
                  new_library=library_dir.new_library_question(Path(ask_new)) if ask_new else None)


@app.post("/settings")
async def save_settings(request: Request):
    """Called by the Settings page whenever a field changes. Answers {"ok", "renaming"} or 400 {"error"}."""
    form = await request.form()
    current = asdict(cfg())
    for f in fields(Config):  # settings that aren't on the page keep their value
        if (f.name in form and isinstance(current[f.name], str | list)
                and f.name not in ("noise_words", "library_root")):  # the library folder: Open / Move library
            val = str(form[f.name]).strip()
            if f.name == "categories":
                current[f.name] = [x.strip() for x in val.split(",") if x.strip()]
            else:
                current[f.name] = val
    current["filename_templates"] = {
        cat: str(form.get(f"filename_template__{cat}", "")).strip()
        for cat in current.get("categories", []) if str(form.get(f"filename_template__{cat}", "")).strip()}
    new = Config(**current)
    errors = new.validate()
    if errors:  # nothing is saved
        return JSONResponse({"error": "; ".join(errors)}, status_code=400)
    old = cfg()
    save_config(new)
    if new.acoustid_api_key.strip() and not old.acoustid_api_key.strip():
        # audio fingerprints are possible now: downloaded songs no name search found may be found by their sound
        with _session() as s:
            for t in s.exec(select(Track).join(AudioFile, AudioFile.track_id == Track.id)
                            .where(Track.db_status == "not_found")):
                might_be_found_now(s, t)
            s.commit()
    renaming = (old.folder_template, old.filename_template, old.filename_templates) != \
        (new.folder_template, new.filename_template, new.filename_templates)
    if renaming:
        jobs.submit("rename", "Rename files to the new naming", job_rename_all)
    return JSONResponse({"ok": True, "renaming": renaming})


# ---------------- online services ----------------

@app.get("/services", response_class=HTMLResponse)
def services_page(request: Request):
    return render(request, "services.html", services=http.status_report())


@app.post("/services/check", response_class=HTMLResponse)
def services_check(request: Request):
    """"Check now": ask every service one small question, then show the list again."""
    http.check_all()
    return render(request, "_services.html", services=http.status_report())


@app.post("/settings/noise", response_class=HTMLResponse)
def settings_noise(request: Request, add: Annotated[str, Form()] = "", remove: Annotated[str, Form()] = ""):
    """Add or remove one of your words to remove from video titles (saved at once). Returns the list."""
    c = cfg()
    words = [w for w in c.noise_words if w != remove] if remove else list(c.noise_words)
    add = " ".join(add.split())
    if add and add.lower() not in {w.lower() for w in words}:
        words.append(add)
    if words != c.noise_words:
        c.noise_words = words
        save_config(c)
    return render(request, "_noise_words.html", c=c)


# ---------------- utils ----------------

def _404():
    raise HTTPException(status_code=404)


def _back(track_id: int, error: str = "") -> RedirectResponse:
    from urllib.parse import quote
    url = f"/tracks/{track_id}" + (f"?error={quote(error)}" if error else "")
    return RedirectResponse(url, status_code=303)
