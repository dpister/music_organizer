"""Music Organizer web UI. Run:  .venv\\Scripts\\python -m music_organizer"""
from __future__ import annotations

import contextlib
import copy
import functools
import html
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path
from collections.abc import Callable
from typing import Annotated, Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

import yt_dlp
from fastapi import Depends, FastAPI, Form, HTTPException, Request, UploadFile
from starlette.background import BackgroundTask
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from sqlalchemy.orm import object_session
from sqlmodel import Session, func, select

from music_organizer import install, procs, recycle, safe_files, server, ytdlp_update
from music_organizer import countries
from music_organizer.config import (
    AUDIO_FORMATS, EXIT_RESTART, LIBRARY_DATA, PROJECT_ROOT, Config, get_data_dir, is_set_up, load_config, keys_of, local_dir, save_config,
    start_library, windows_country,
)
from music_organizer.db.models import utcnow  # noqa: I001
from music_organizer.db.models import EDITABLE_FIELDS, Action, Alias, AudioFile, Job, Playlist, PlaylistEntry, Source, Track, Untracked
from music_organizer.db import session as db_session
from music_organizer.db.session import get_engine, get_session
from music_organizer.export.playlists import export_all
from music_organizer.importers.files import AlreadyThere, asks_youtube, import_file
from music_organizer.importers.youtube_playlist import ImportReport, import_entry, import_playlist, snapshot_source
from music_organizer.metadata.covers import load_origin, normalize_cover, save_cover, saved_thumbnail, source_thumbnails
from music_organizer.metadata.mp3_gain import GainError
from music_organizer.metadata import answers, http, musicdb, voices
from music_organizer.metadata.artists import finalize, split_artists
from music_organizer.metadata.tagger import AUDIO_EXTENSIONS, read_tags, remove_empty_dirs, render_relative_path
from music_organizer.metadata.title_parser import OLD_VARIANTS, VARIANT_LABELS, VARIANTS
from music_organizer.services import automatic, beside, cleanup, collector, connection, duplicates, file_types, follow_up, history, jobs, library_dir, normalize, outages, replay, search, search_log, setup, sign_in, storage, time_left, tools, untracked, verified, videos, youtube_units
from music_organizer.services.edits import EditError, set_field
from music_organizer.services.library import (
    playlists_of, PlaylistError, add_to_playlist, audio_file_for, create_playlist, delete_playlist, delete_song, file_exists, free_playlist_name,
    names_source, playlist_tracks, preferred_source, remove_from_playlist, reorder_playlist,
    rename_playlist, sync_track_file,
)
from music_organizer.services.matching import (
    approve, check_track, forget_wrong_entries, has_entry, mark_not_found, might_be_found_now, names_verified,
    cover_not_automatic, is_thumbnail, keep_cover,
    redetect_cover,
    OWN_COVERS, remove_cover, remove_entry, unapprove,
)
from music_organizer.services import aliases as alias_service
from music_organizer.services import rows as rows_service
from music_organizer.services.naming import (
    NAME_FIELDS, apply_playlist_category, reset_field,
    start_from_video,
)
from music_organizer.services.youtube_first import Refused, Step, YouTubeFirst
from music_organizer.sources import youtube_account
from music_organizer.sources.download import IN_USE, DownloadError, Fetched, Overtaken, convert, download_track, fetch_again, fetch_song, file_song, put_file, usable_preview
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
SIGN_IN_LOOK = 600  # seconds between two looks whether the YouTube sign-in is 7 days old (a file is read)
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
    interrupted = jobs.mark_interrupted_jobs()
    answers.forget_old()  # (kept answers too old to be used again)
    for note in library_dir.take_notices():  # "Your data moved into the library", "The library moved"
        if not (note.get("job") and jobs.finish_job(note["job"], note["message"])):
            jobs.submit("notice", note["label"], lambda _ctx, msg=note["message"]: msg)
    with Session(get_engine()) as s:
        if alias_service.tidy(s):
            s.commit()
        todo = artist_cleanup_needed(s)
    if todo:
        jobs.submit_tracks("cleanup", f"Clean up artist names of {len(todo)} songs", job_artist_cleanup, todo)
    if "rename" in interrupted:  # else the files would have two kinds of names
        rename_all()
    auto_check()
    closing = threading.Event()
    threading.Thread(target=watch_sign_in, args=(closing,), name="sign-in", daemon=True).start()
    threading.Thread(target=watch_cleanup, args=(closing,), name="clean-up", daemon=True).start()
    threading.Thread(target=watch_updates, args=(closing,), name="updates", daemon=True).start()
    yield
    closing.set()
    http.save_usage()  # API call counts survive restarts


def watch_sign_in(closing: threading.Event) -> None:
    """Notices when the YouTube sign-in ends after 7 days (youtube_account.check_ended), also between two starts."""
    while True:
        try:
            youtube_account.check_ended(cfg())
        except jobs.JobCancelled:  # closing
            return
        except Exception:  # noqa: BLE001 - looked at again
            logging.getLogger("libsync").warning("The YouTube sign-in couldn't be checked", exc_info=True)
        if closing.wait(SIGN_IN_LOOK):
            return


CLEANUP_AFTER = 600.0   # s after the app start (nothing changes at app start)
CLEANUP_LOOK = 3600.0


def watch_cleanup(closing: threading.Event) -> None:
    """Starts the daily clean-up (services/cleanup.py)."""
    wait = CLEANUP_AFTER
    while not closing.wait(wait):
        wait = CLEANUP_LOOK
        try:
            if cleanup.due():
                jobs.submit("storage", "Daily clean-up", cleanup.run, quiet=True)
        except Exception:  # noqa: BLE001 - looked at again
            logging.getLogger("libsync").warning("The clean-up couldn't be started", exc_info=True)


def watch_updates(closing: threading.Event) -> None:
    """Once a week: is there a newer version of a downloaded program? (services/tools.py; Settings, Setup says so.)"""
    wait = CLEANUP_AFTER
    while not closing.wait(wait):
        wait = CLEANUP_LOOK
        try:
            if tools.updates_due():
                tools.look_for_updates()
        except jobs.JobCancelled:  # closing
            return
        except Exception:  # noqa: BLE001 - looked at again
            logging.getLogger("libsync").warning("Newer versions of the programs couldn't be looked up", exc_info=True)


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
# What each action does to the other states of a song: docs/actions.md.
# One name and one icon per action, everywhere (buttons, menus, help texts): L.<action> is the button content
# (icon + name), N.<action> the plain name for titles and confirmations, I.<action> the icon alone (its name on hover). Icons: static/icons.svg (Lucide).
ACTIONS = {
    "db_accept": ("check", "Use found DB Entry"),
    "db_search": ("search", "Search DB"),
    "db_own": ("plus", "Add own DB Entry"),
    "db_approve": ("circle-check", "Approve DB"),
    "db_unapprove": ("x", "Remove DB approval"),
    "db_remove": ("minus", "Remove DB Entry"),
    "db_wrong": ("ban", "Mark wrong DB Entry"),
    "db_forget": ("undo-2", "Forget wrong DB Entries"),
    "db_wrong_show": ("arrow-right", "Show wrong DB Entries"),  # a link to them on the song page
    "data_auto": ("wand-sparkles", "Automatic Data"),
    "data_approve": ("circle-check", "Approve Data"),
    "data_unapprove": ("x", "Remove Data approval"),
    "cover_auto": ("wand-sparkles", "Automatic Cover"),
    "cover_upload": ("upload", "Upload my own Cover"),
    "cover_keep_file": ("circle-check", "Keep File Cover"),
    "cover_keep_thumbnail": ("circle-check", "Keep Thumbnail"),
    "cover_none": ("image-off", "No Cover"),
    "download": ("download", "Download"),
    # {type}: the library's file type (Config.audio_format)
    "convert": ("refresh-cw", "Convert to {type}"),
    "redownload": ("download", "Re-download as {type}"),
    "file_restore": ("undo-2", "Restore {type} file"),
    "normalize": ("music", "Normalize"),  # Settings
    "video_check": ("refresh-cw", "Check Video"),
    "video_find": ("search", "Find another source"),
    "video_more": ("search", "Find more sources"),  # song page: beside video_show; source window: instead of video_next on the last source
    "source_show": ("music", "Show source"),  # one source, in the window of video_show
    "video_show": ("music", "Show alternative sources"),  # instead of video_find once there are some
    "video_search": ("external-link", "Search on YouTube"),
    "video_add": ("link", "Add source link"),
    "video_youtube": ("square-play", "Replace Video on YouTube"),
    "local_only": ("check", "Mark as local only"),
    "local_only_off": ("x", "Remove local only mark"),
    "video_local": ("check", "Replace source link locally"),
    "video_next": ("arrow-right", "Show next"),
    "video_back": ("arrow-left", "Previous source"),
    "source_wrong": ("ban", "Mark wrong source"),
    "source_forget": ("undo-2", "Forget"),
    "sources_forget": ("undo-2", "Forget wrong sources"),
    "dup_merge": ("merge", "Merge into this Song"),  # (the History entry of the song that stays)
    "dup_merge_into": ("merge", "Merge this Song into {name}"),
    "dup_merge_from": ("merge", "Merge {name} into this Song"),
    "dup_different": ("x", "Not a duplicate"),
    "dup_forget": ("undo-2", "Might be a duplicate"),
    "reset_song": ("rotate-ccw", "Reset Song"),
    "song_delete": ("trash-2", "Delete Song"),
    "job_stop": ("square-filled", "Stop"),
    "job_dismiss": ("x", "Dismiss"),
    "jobs_clear": ("x", "Clear finished jobs"),
    "follow_up_drop": ("x", "Drop"),
    "app_restart": ("rotate-cw", "Restart LibSync"),
    "app_quit": ("power", "Quit LibSync"),
    "jobs_hide": ("panel-right-close", "Hide the jobs panel"),
    "jobs_show": ("panel-right-open", "Show the jobs panel"),
    "actions_hide": ("chevron-up", "Hide the buttons"),
    "actions_show": ("chevron-down", "Show the buttons"),
    "filter_apply": ("check", "Show songs"),
    "filter_clear": ("x", "Clear filter"),
    "library_open": ("folder-open", "Open another library"),
    "library_move": ("folder-input", "Move library here"),
    "shortcut_here": ("link", "Make a shortcut here"),
    "shortcut_remove": ("x", "Remove this shortcut"),
    "tool_download": ("download", "Download it"),
    "tools_download": ("download", "Download both"),
    "app_folder": ("folder-open", "Open LibSync's folder"),
    "deno_banner_close": ("x", "Close"),
    "db_use_other": ("rotate-ccw", "Use the other one"),
    "db_keep_this": ("check", "Keep this one"),
    "library_new": ("plus", "Create a new, empty library"),
    "import_one": ("plus", "Import"),
    "import_back": ("undo-2", "Add back"),
    "import_selected": ("plus", "Import selected"),
    "playlist_link": ("link", "Save link"),
    "untracked_delete": ("trash-2", "Delete"),
    "delete_selected": ("trash-2", "Delete selected"),
    "check_untracked": ("refresh-cw", "Check now"),
    "files_choose": ("upload", "Choose audio files"),
    "folder_choose": ("folder-open", "Choose a folder"),
    "youtube_sign_in": ("external-link", "Sign in with Google"),
    "youtube_sign_out": ("x", "Sign out"),
    "youtube_test": ("refresh-cw", "Test again"),
    "youtube_notice_close": ("x", "Close"),
    "storage_clear": ("trash-2", "Clear"),
    "tool_update": ("refresh-cw", "Update"),
    "history_undo": ("undo-2", "Undo"),
    "history_redo": ("redo-2", "Redo"),
    "history_undo_all": ("undo-2", "Undo for all"),
    "outage_wait": ("clock", "Wait"),
    "outage_continue": ("arrow-right", "Continue without"),
    "outage_stop": ("x", "Stop"),
    "outage_open": ("triangle-alert", "Decide"),
    "outage_change": ("rotate-cw", "Change"),
    "sign_in_again": ("external-link", "Sign in again"),
    "sign_in_cancel": ("x", "Cancel"),
}
history.NAMES.update({k: name for k, (_icon, name) in ACTIONS.items()})
# What the confirmation window (templates/base.html) says before an action deletes something:
# title, text, note, the name of its button. C.<key> renders the attributes: <button … {{ C.cover_none }}>; a text of
# its own: {{ confirm("Title?", "Text", "Note", "OK") }}.
CONFIRMS = {
    "cover_none": ("Remove the cover?", "The song gets no cover at all, and a database search never adds one.",
                   "Automatic Cover brings back an official cover or the thumbnail, but not your own cover.", "Remove Cover"),
    "cover_own": ("Replace your own cover?", "The cover you uploaded or kept is deleted.", "", "Replace Cover"),
}


def confirm_attrs(title: str, text: str = "", note: str = "", ok: str = "Delete", options: list[dict] = (),
                  one: tuple | None = None, changes: dict | None = None, left: str = "", cost: dict | None = None) -> Markup:
    """The attributes that make a form or button ask first (the confirmation window in templates/base.html).
    options: tick boxes in that window (confirm_option); the answers are sent along. one: the same five, and left, for a
    single selected song (the Actions box). left: what isn't changed, set apart (YouTubeAccess.left_out). changes: a table of what changes under the tick boxes, {"cols": [the two
    columns], "rows": [[what, first, second, after, {tick box: after when ticked} or None]]}. cost: what to ask /youtube-cost for the line about YouTube's
    daily limit: {"action", ...}; without "ids": the selected songs."""
    attrs = Markup('data-confirm="{}" data-confirm-text="{}" data-confirm-note="{}" data-confirm-ok="{}"').format(title, text, note, ok)
    if left:
        attrs += Markup(' data-confirm-left="{}"').format(left)
    if options:
        attrs += Markup(' data-confirm-options="{}"').format(json.dumps(list(options)))
    if changes:
        attrs += Markup(' data-confirm-changes="{}"').format(json.dumps(changes))
    if cost:
        attrs += Markup(' data-confirm-cost="{}"').format(json.dumps(cost))
    return attrs + (Markup(' data-confirm-one="{}"').format(json.dumps(_question(one))) if one else "")


def _question(texts: tuple) -> dict:
    return dict(zip(("title", "text", "note", "ok", "options", "left"), texts))


SIGN_IN_FIRST = "sign in to YouTube first: Settings, Setup"


@dataclass(frozen=True)
class YouTubeAccess:
    """Can LibSync change your YouTube playlists? Every option to act on YouTube is shown; without a working sign-in
    it is greyed out with `why` (or, for one playlist, for_playlist)."""
    why: str = ""
    foreign: frozenset[str] = frozenset()  # YouTube's ids of the imported playlists of other channels
    ended: bool = False  # Google ended the sign-in and you didn't close the notice about it
    ends: datetime | None = None  # it ends within a day (youtube_account.ends_soon), and you didn't close that notice
    ends_sure: bool = False

    def for_playlist(self, pl: Playlist) -> str:
        if self.why or youtube_account.playlist_id(pl.origin_url) not in self.foreign:
            return self.why
        return ANOTHER_CHANNEL

    def split(self, playlists: list[Playlist]) -> tuple[list[Playlist], list[str]]:
        """(the playlists an action can change, the names of those of another channel: it leaves them alone)."""
        mine: list[Playlist] = []
        theirs: list[str] = []
        for pl in playlists:
            if youtube_account.playlist_id(pl.origin_url) in self.foreign:
                theirs.append(pl.name)
            else:
                mine.append(pl)
        return mine, theirs

    def why_none(self, playlists: list[Playlist]) -> str:
        """Why an action can't change any of these playlists on YouTube ("" if it can)."""
        if self.why or not playlists or self.split(playlists)[0]:
            return self.why
        return ANOTHER_CHANNEL if len(playlists) == 1 else "they aren't playlists of the channel you signed in with"

    def left_out(self, playlists: list[Playlist] | None, kept: bool = False) -> str:
        """The line of a confirmation when only some of the playlists can be changed. None: selected songs, any playlist.
        kept: the tick box is about keeping the video."""
        if self.why or not self.foreign:
            return ""
        if playlists is None:
            return ("Always kept in playlists that don't belong to your channel." if kept else
                    "Playlists that don't belong to your channel aren't changed.")
        mine, theirs = self.split(playlists)
        return not_changed(theirs, "Always kept in" if kept else "Not changed:") if mine else ""


ANOTHER_CHANNEL = "it isn't a playlist of the channel you signed in with"


def _quoted(names: list[str], most: int = 3) -> str:
    """“A”, “B” and 4 more"""
    names = list(dict.fromkeys(names))
    return ", ".join(f"“{n}”" for n in names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def _not_yours(names: list[str]) -> str:
    return "it doesn't belong to your channel" if len(names) == 1 else "they don't belong to your channel"


def not_changed(names: list[str], how: str = "Not changed:") -> str:
    """The playlists of another channel an action leaves alone, for its confirmation ("" if none)."""
    return f"{how} {_quoted(names)}. {_not_yours(names).capitalize()}." if names else ""


def left_alone(names: list[str]) -> str:
    """What a job says about the playlists of another channel it didn't try to change ("" if none)."""
    if not names:
        return ""
    names = list(dict.fromkeys(names))
    return f" Not changed, because {_not_yours(names)}: {_quoted(names, 8)}."


def youtube_access(c: Config) -> YouTubeAccess:
    who = youtube_account.account(c)
    if who is None:
        return YouTubeAccess(SIGN_IN_FIRST)
    if who.get("ended"):
        return YouTubeAccess("the YouTube sign-in has ended: sign in again in Settings, Setup",
                             ended=not who.get("notice_closed"))
    if who.get("problem"):
        return YouTubeAccess("the YouTube sign-in doesn't work: see Settings, Setup")
    ends, sure = (None if who.get("soon_closed") else youtube_account.ends_soon(who)) or (None, False)
    return YouTubeAccess("", frozenset(who.get("foreign") or ()), ends=ends, ends_sure=sure)


def confirm_option(name: str, label: str, ticked: bool = False, why_not: str = "", left: str = "") -> dict:
    """A tick box of the confirmation window, sent as name=true/false. why_not: it can't be changed, and why. left: a
    line of its own under it, what it leaves alone (YouTubeAccess.left_out)."""
    return {"name": name, "label": label, "ticked": ticked, "why_not": why_not, "left": "" if why_not else left}


def playlist_question(pl: Playlist, what: str, add: bool, yt: YouTubeAccess, r: dict | None = None,
                      many: bool = False) -> tuple | None:
    """What the confirmation window asks before songs go into a playlist or out of it: (title, text, note, button,
    tick boxes), for confirm_attrs. Only in LibSync, or on YouTube too? what: "“Title”" or "The selected songs" (many);
    r: the song (track_view), None for selected ones. Adding asks only where YouTube is a question, else: None."""
    it, are = ("them", "are") if many else ("it", "is")
    if add:
        if pl.only_here or (r and pl.id in r["video_in"]):
            return None
        why = yt.for_playlist(pl)
        if r and (r["src"] is None or r["src"].platform != "youtube"):
            why = "the song has no YouTube video"
        elif r and r["dead"]:
            why = "its video is gone"
        return ("Add to playlist?", f"{what} {are} added to “{pl.name}”.", "", "Add",
                [confirm_option("youtube", f"Also add {it} to the YouTube playlist", why_not=why)])
    note = f"The song{'s stay' if many else ' stays'} in your library."
    if pl.only_here or (r and pl.id not in r["on_youtube"]):
        return ("Remove from playlist?", f"{what} {are} taken out of “{pl.name}”.", note, "Remove", [])
    note += " What stays in the YouTube playlist is listed on the Import page. There is no undo on YouTube."
    return ("Remove from playlist?", f"{what} {are} taken out of “{pl.name}”.", note, "Remove",
            [confirm_option("youtube", f"Also remove {it} from the YouTube playlist", why_not=yt.for_playlist(pl))])


def ask_playlist(pl: Playlist, add: bool, yt: YouTubeAccess, r: dict | None = None) -> Markup:
    """playlist_question on a button that adds or removes. r: the song (track_view), None: the selected songs."""
    question, one = _playlist_questions(pl, add, yt, r)
    return confirm_attrs(*question, one=one, cost=_playlist_cost(pl, add, r)) + (Markup(" data-confirm-adds") if add else "") if question else Markup("")


def _playlist_cost(pl: Playlist, add: bool, r: dict | None) -> dict:
    return {"action": "playlist_add" if add else "playlist_remove", "playlist_id": pl.id} | _ids(r)


def _ids(r: dict | None) -> dict:
    """confirm_attrs' cost: this song (track_view), None: the selected ones."""
    return {"ids": [r["t"].id]} if r else {}


def ask_playlist_box(pl: Playlist, yt: YouTubeAccess, r: dict | None = None) -> Markup:
    """playlist_question on a tick box: unticking it removes, ticking it adds (data-confirm-tick)."""
    attrs, (add, one) = ask_playlist(pl, False, yt, r), _playlist_questions(pl, True, yt, r)
    if add:
        attrs += Markup(' data-confirm-tick="{}"').format(json.dumps(
            _question(add) | {"cost": _playlist_cost(pl, True, r)} | ({"one": _question(one)} if one else {})))
    return attrs


def _playlist_questions(pl: Playlist, add: bool, yt: YouTubeAccess, r: dict | None) -> tuple[tuple | None, tuple | None]:
    """(the question, the one for a single selected song)."""
    if r is not None:
        return playlist_question(pl, f"“{r['t'].title}”", add, yt, r), None
    return (playlist_question(pl, "The selected songs", add, yt, many=True),
            playlist_question(pl, "The selected song", add, yt))


def local_only_lists(yt: YouTubeAccess, on: bool, r: dict) -> tuple[list[Playlist], str]:
    """(the YouTube playlists the song's video can leave (on) or be added to again when it is (un)marked as local
    only, why that isn't possible). No playlists: YouTube is no question, as for a song without a YouTube video."""
    lists = r["on_lists"] if on else r["missing_lists"]
    if yt.why or not lists or (not on and (r["src"] is None or r["src"].platform != "youtube")):
        return [], ""
    if not on and r["dead"]:
        return lists, "its video is gone"
    return yt.split(lists)[0] or lists, yt.why_none(lists)


def ask_local_only(yt: YouTubeAccess, on: bool, r: dict | None = None) -> Markup:
    """Mark as local only (on) / Remove local only mark: with a sign-in that works, asks whether the video also leaves
    the YouTube playlists / is added to them again. Without one, or where YouTube is no question: nothing is asked.
    r: the song (track_view), None: the selected songs (library.html asks only if it matters for one of them)."""
    lists, why = local_only_lists(yt, on, r) if r else ([], "")
    if yt.why or (r and not lists):
        return Markup("")

    def question(many: bool) -> tuple:
        what = f"“{r['t'].title}”" if r else "The selected songs" if many else "The selected song"
        it, s = ("their videos", "s") if many else ("its video", "" if r and len(lists) == 1 else "s")
        names = " " + _quoted([pl.name for pl in lists]) if r else ""
        left = yt.left_out((r["on_lists"] if on else r["missing_lists"]) if r else None)
        if on:
            return (f"Mark {'the selected songs' if many else 'this song'} as local only?",
                    f"{what} {'stay' if many else 'stays'} in your library and in the LibSync playlists, without needing a video.",
                    "A video that stays in a YouTube playlist is listed on the Import page.", N_LOCAL_ONLY[on],
                    [confirm_option("youtube", f"Also remove {it} from your YouTube playlist{s}{names}", why_not=why, left=left)])
        return (f"Remove the local only mark{'s' if many else ''}?", f"{what} {'need' if many else 'needs'} a video again.", "",
                N_LOCAL_ONLY[on],
                [confirm_option("youtube", f"Also add {it} to your YouTube playlist{s}{names} (at the end)", why_not=why, left=left)])
    cost = {"action": "local_only" if on else "local_only_off"} | _ids(r)
    attrs = confirm_attrs(*question(False), cost=cost) if r else confirm_attrs(*question(True), one=question(False), cost=cost)
    return attrs if on else attrs + Markup(" data-confirm-adds")


N_LOCAL_ONLY = {True: ACTIONS["local_only"][1], False: ACTIONS["local_only_off"][1]}


def ask_delete_song(yt: YouTubeAccess, r: dict | None = None) -> Markup:
    """Delete Song asks what to keep: the file, the video in the YouTube playlist (only what the song has).
    r: the song (track_view), None: the selected songs."""
    def question(many: bool) -> tuple:
        s, its, options = "s" if many else "", "Their" if many else "Its", []
        if r is None or r["has_file"]:
            options.append(confirm_option("keep_file", f"Keep the audio file{s}", True))
        if r is None or r["on_youtube"]:
            lists = "s" if many or (r and len(r["on_youtube"]) > 1) else ""
            on = r["on_lists"] if r else None
            options.append(confirm_option("keep_video", f"Keep the video{s} in your YouTube playlist{lists}", True,
                                          yt.why_none(on or []), yt.left_out(on, kept=True)))
        note = (f"What you keep is listed under Untracked songs on the Import page. {'Deleted audio files go' if many else 'A deleted audio file goes'} "
                "to the Recycle Bin; there is no undo on YouTube.") if options else ""
        text = (f"They leave the library and their playlists. {its} names, hints, history and covers are lost." if many else
                f"{f'“{r['t'].title}”' if r else 'It'} leaves the library and its playlists. {its} names, hints, history and cover are lost.")
        return f"Delete {'the selected songs' if many else 'this song' if r else 'the selected song'}?", text, note, f"Delete Song{s}", options
    cost = {"action": "song_delete"} | _ids(r)
    return confirm_attrs(*question(False), cost=cost) if r else confirm_attrs(*question(True), one=question(False), cost=cost)


def merge_youtube(session: Session, keep: Track, other: Track, yt: YouTubeAccess) -> tuple[dict[int, dict], list[str]]:
    """The YouTube part of merging `other` into `keep` (duplicates.youtube_plan), as things are before the merge:
    (the plan without the playlists of another channel, the names of those)."""
    taken = duplicates.taken_parts(session, keep, other)
    mine, theirs = preferred_source(session, keep), preferred_source(session, other)
    new = theirs if "video" in taken else mine
    places = untracked.on_youtube(session, other)
    if "video" in taken and mine is not None:  # the song's own video makes way for the new one too
        places |= {v: ids for v, ids in untracked.on_youtube(session, keep).items() if v == mine.external_id}
    youtube_new = new is not None and new.platform == "youtube"
    there = set(untracked.on_youtube(session, keep).get(new.external_id, []) + places.get(new.external_id, [])) \
        if youtube_new else set()
    playlists = set(session.exec(select(PlaylistEntry.playlist_id).where(PlaylistEntry.track_id.in_((keep.id, other.id)))))
    plan = duplicates.youtube_plan(new.external_id if youtube_new else "", youtube_new and new.alive, places, there,
                                   playlists)
    lists = {pid: session.get(Playlist, pid) for pid in plan}
    foreign = [pl.name for pid, pl in lists.items() if pl is None or not pl.origin_url or yt.for_playlist(pl)]
    return {pid: step for pid, step in plan.items() if lists[pid] is not None and lists[pid].name not in foreign}, foreign


def _cap(text: str) -> str:
    return text[0].upper() + text[1:]


def dup_details(session: Session, v: dict) -> dict:
    """What the Possible duplicates table says about a song (v: track_view): its fields ("none" if empty), DB entry,
    your hints and locks, how many History entries it has, and its issues (the yellow note)."""
    t = v["t"]
    marks = [f"{history.FIELD_NAMES.get(f, f)} ({'locked' if f in (t.locked_fields or []) else 'hint'})"
             for f in dict.fromkeys([*(t.locked_fields or []), *(t.hinted_fields or [])])]
    return {"issues": duplicates.issues(session, cfg(), t), "entry": duplicates.entry_state(t),
            "fields": [(label, VARIANT_LABELS.get(t.variant, t.variant) if f == "variant" else getattr(t, f) or "none")
                       for f, label in duplicates.COMPARED.items()],
            "marks": ", ".join(marks),
            "history": len(session.exec(select(Action.id).where(Action.track_id == t.id, Action.merged_into == None)).all())}  # noqa: E711


def merge_view(session: Session, r: dict, o: dict, name: str, yt: YouTubeAccess) -> dict:
    """One possible duplicate on the song page: r this song, o the duplicate (track_view), name what the page calls it
    ("Duplicate 1"). {"name", "details": dup_details, "differs": what differs from this song, "into": the confirmation
    of merging this song into the duplicate, "from": of merging the duplicate into this song}."""
    return {"name": name, "details": dup_details(session, o),
            "differs": {what for what, _a, _b in duplicates.differs(r["t"], o["t"])},
            "into": _merge_ask(session, o, r, name, "this song", yt),
            "from": _merge_ask(session, r, o, "this song", name, yt)}


def _merge_ask(session: Session, k: dict, o: dict, kn: str, on: str, yt: YouTubeAccess) -> Markup:
    """The confirmation of merging o into k (track_views), called on and kn on the page: three sentences, the tick
    boxes, and a table of what changes (data-confirm-changes)."""
    keep, other = k["t"], o["t"]
    taken = duplicates.taken_parts(session, keep, other)
    plan, foreign = merge_youtube(session, keep, other, yt)
    both_files = k["has_file"] and o["has_file"]
    options = []
    if both_files:
        options.append(confirm_option("use_other_file", f"Use the file of {on} instead of the file of {kn}"))
    why_yt = yt.why or (f"the videos of {on} are in none of the song's YouTube playlists, or the video of {kn} "
                        "can't go in" if not plan and not foreign else
                        "it isn't a playlist of the channel you signed in with" if not plan else "")
    label = f"Also on YouTube: the video of {kn} in every YouTube playlist either song is in"
    options.append(confirm_option("youtube", label, why_not=why_yt, left=not_changed(foreign)))
    # the names stay this song's, its DB entry too; what it has none of comes from the other one
    filled = {duplicates.COMPARED[f] for f in duplicates.filled_names(keep, other)} | ({"DB entry"} if "database" in taken else set())
    rows = [[what, a, b, a if what in filled else b] for what, a, b in duplicates.differs(other, keep)]

    def video(src: Source | None) -> str:
        return "none" if src is None else (src.title or src.external_id) + ("" if src.alive else " (gone)")
    if "video" in taken:
        rows.append(["Video", video(o["src"]), video(k["src"]), f"{video(o['src'])} (stands in: the names stay)"])
    has = {t.id: "yes" if t.cover_path else "none" for t in (keep, other)}
    if has[keep.id] != has[other.id]:
        rows.append(["Cover", has[other.id], has[keep.id], f"the cover of {on}" if "cover" in taken else has[keep.id]])
    if k["has_file"] or o["has_file"]:
        kf, of = (Path(v["file"].path).name if v["has_file"] else "none" for v in (k, o))
        after = kf if k["has_file"] else of
        rows.append(["Audio File", of, kf, after + (" (the other one to the Recycle Bin)" if both_files else ""),
                     {"use_other_file": of + " (the other one to the Recycle Bin)"} if both_files else None])
    sources = {t.id: [video(src) for src in session.exec(select(Source).where(Source.track_id == t.id, Source.suggested == False)  # noqa: E712
                                                    .order_by(Source.id))] for t in (keep, other)}
    rows.append(["Sources", sources[other.id] or "none", sources[keep.id] or "none",  # (lists: one entry each)
                 sources[keep.id] + sources[other.id] or "none"])
    rows.append(["Playlists", ", ".join(o["playlists"]) or "—", ", ".join(k["playlists"]) or "—",
                 ", ".join(sorted({*k["playlists"], *o["playlists"]}, key=str.lower)) or "—"])
    mine, theirs = (dup_details(session, v) for v in (k, o))
    if theirs["marks"]:
        rows.append(["Hints and locks", theirs["marks"], mine["marks"] or "none", mine["marks"] or "none"])
    if theirs["history"]:
        rows.append(["History", f"{theirs['history']} entries", f"{mine['history']} entries",
                     f"{mine['history'] + 1} entries, those of {on} under the merge"])
    text = f"{_cap(on)} becomes part of {kn}. {_cap(kn)} stays in the playlists of both songs. There is no undo."
    return confirm_attrs(f"Merge {on} into {kn}?", text, "", "Merge", options, cost={"action": "dup_merge", "ids": [keep.id, other.id]},
                         changes={"cols": [_cap(on), _cap(kn)], "rows": [[*row, None][:5] for row in rows]})


ICONS = HERE / "static" / "icons.svg"
ICONS_VERSION = int(ICONS.stat().st_mtime)  # browsers never use a stale cached copy


@functools.cache  # (thousands per page: a few dozen different ones)
def icon(name: str, cls: str = "") -> Markup:
    """An icon from static/icons.svg, drawn in the text colour at the text size (CSS: svg.i)."""
    return Markup('<svg class="i{}" aria-hidden="true"><use href="/static/icons.svg?v={}#{}"></use></svg>').format(
        f" {cls}" if cls else "", ICONS_VERSION, name)


ACTION_NAMES = {key: name for key, (_icon, name) in ACTIONS.items()}
ACTION_LABELS = {key: icon(ic) + Markup(" ") + name for key, (ic, name) in ACTIONS.items()}
ACTION_ICONS = {key: icon(ic) for key, (ic, _name) in ACTIONS.items()}  # an icon-only button (its name on hover)
OWN_ENTRY_HELP = ("Paste the link of the song in a music database: a Deezer track, a MusicBrainz recording or an "
                  "Apple Music song. It is checked like a found entry: if it doesn't fit the video it is only "
                  "\"Unsure DB\" until you use it.")
templates.env.globals.update(VARIANTS=VARIANTS, VARIANT_LABELS=VARIANT_LABELS, EDITABLE_FIELDS=EDITABLE_FIELDS,
                             L=ACTION_LABELS, N=ACTION_NAMES, I=ACTION_ICONS, icon=icon,
                             C={key: confirm_attrs(*texts) for key, texts in CONFIRMS.items()}, confirm=confirm_attrs,
                             ask_playlist=ask_playlist, ask_playlist_box=ask_playlist_box, ask_delete_song=ask_delete_song, ask_local_only=ask_local_only,
                             local_only_lists=local_only_lists, has_cookies=has_cookies, OWN_ENTRY_HELP=OWN_ENTRY_HELP, entry_url=musicdb.entry_url,
                             outage=outages.state, follow_up=follow_up.waiting, hour_wait=http.hour_wait, waits_for=lambda job_id: waits_for(job_id), sign_in_question=sign_in.state, silent_services=lambda: silent_services(), offline=connection.banner,
                             near_limit=http.near_limit,
                             search_needs=lambda t, c: " ".join(search_needs([t], c)),
                             has_entry=has_entry, can_approve_db=lambda t: can_approve_db(t), unverified=verified.lines, running_job=jobs.running_label, can_restart=server.under_launcher,
                             # changes whenever style.css changes, so browsers never use a stale cached copy
                             asset_version=int((HERE / "static" / "style.css").stat().st_mtime))


def cfg() -> Config:
    return load_config()


_untracked_kept: tuple[int, int] | None = None  # (rows_service.changes.version of its tables, the number)
UNTRACKED_TABLES = ("track", "source", "audiofile", "playlist", "playlistentry", "untracked")  # (what it reads)


def untracked_count() -> int:
    """The number at "Import" in the navigation bar: found by a check, not imported yet. On every page and with the
    jobs panel every 2 s: worked out again only after a write to a table it reads (services/rows.py counts them;
    opening another library is one too)."""
    global _untracked_kept
    if not is_set_up() or library_dir.in_use_warning or db_session._engine is None:
        return 0
    writes = rows_service.changes.version(*UNTRACKED_TABLES)
    if _untracked_kept is not None and _untracked_kept[0] == writes:
        return _untracked_kept[1]
    with Session(get_engine()) as s:
        n = untracked.count(s, cfg())
    _untracked_kept = (writes, n)
    return n


def ago(when: datetime) -> str:
    """'just now', '12 minutes ago', '3 days ago' (the database keeps UTC)."""
    minutes = int((utcnow() - when.replace(tzinfo=utcnow().tzinfo)).total_seconds() // 60)
    for size, unit in ((1440, "day"), (60, "hour"), (1, "minute")):
        if minutes >= size:
            n = minutes // size
            return f"{n} {unit}{'' if n == 1 else 's'} ago"
    return "just now"


def day_time(when: datetime) -> str:
    """'today at 14:30', 'tomorrow at 09:00' (local time, within a day)."""
    return f"{'today' if when.date() == datetime.now().date() else 'tomorrow'} at {when.strftime('%H:%M')}"


def silent_services() -> dict[str, str]:
    """The services that didn't respond a moment ago, in words: a search of one song that needs one asks first
    (templates/base.html, data-asks). Without an internet connection it isn't started anyway (connection.require)."""
    return {} if connection.known_offline() else {s: f"{search_log.service_name(s)} did not respond "
               + (f"{int(ago_ // 60)} minute{'' if ago_ < 120 else 's'} ago" if ago_ >= 60 else "a moment ago")
            for s, ago_ in http.recently_silent().items()}



# ((version of its tables, the settings), when, how long it took, the number)
_library_kept: tuple[tuple[int, Config], float, float, int] | None = None
LIBRARY_TABLES = (*UNTRACKED_TABLES, "duplicatepair")


def library_count() -> int:
    """The number at "Library" in the navigation bar: songs under Unresolved state or Not downloaded (one that
    is both counts once). On every page and with the jobs panel
    every 2 s: worked out again after a write to a table it reads, a changed setting (the file type: Format), or after
    STATE_KEPT_FOR (a file deleted outside the app); while a job writes all the time, at most a tenth of the time goes into it."""
    global _library_kept
    if not is_set_up() or library_dir.in_use_warning or db_session._engine is None:
        return 0
    c, writes, start = cfg(), rows_service.changes.version(*LIBRARY_TABLES), time.monotonic()
    if _library_kept is not None:
        (kept, settings), at, took, n = _library_kept
        if settings == c and start - at < (STATE_KEPT_FOR if kept == writes else 10 * took):
            return n
    with Session(get_engine()) as s:
        tracks = list(s.exec(select(Track)))
        pre, shared = rows_service.prefetch(s, tracks), _shared(s, c)
        views = (_light_view(s, c, t, pre, shared, filename=False) for t in tracks)
        n = sum(any(QUICK_FILTERS[key][1](r) for key in ("fix", "missing")) for r in views)
    now = time.monotonic()
    _library_kept = ((writes, c), now, now - start, n)
    return n


templates.env.globals.update(untracked_count=untracked_count, library_count=library_count, country_label=countries.label)
templates.env.filters.update(ago=ago, day_time=day_time)
templates.env.globals.update(incomplete_message=search_log.message, search_log=search_log.view)


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    c = cfg()
    return templates.TemplateResponse(request, name, {"cfg": c, "db_conflict": db_conflict(),
                                                      "yt": youtube_access(c), **ctx})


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


def for_song(ctx: jobs.JobContext, done: int, total: int, track_id: int, work, label=None):
    """One song of a job, in a replay unit (services/replay.py): `work(s, track)` runs again after each online answer
    it needs while it holds the write lock, so it counts and collects nothing itself: what it returns is the song's
    result, committed. None: the song is gone, or comes again. No commit before its last online call."""
    title = ""

    def run(s: Session):
        nonlocal title
        track = s.get(Track, track_id)
        if track is None:
            return None
        title = (label or (lambda t: t.title))(track)
        ctx.progress(done, total, title)
        result = work(s, track)
        s.commit()
        return result
    result = None  # (also when the run is thrown away: the song comes again, services/collector.py)
    with http.counting() as calls:  # the calls per song and service, in the log (docs/jobs.md, Behaviour)
        with contextlib.suppress(collector.SongWaits):
            result = replay.unit(run, seen=collector.seen())
    if calls:
        logging.getLogger("libsync").info("Calls for song %s “%s”: %s", track_id, title, http.calls_text(calls))
        ctx.calls = getattr(ctx, "calls", Counter()) + calls  # type: ignore[attr-defined]
        ctx.songs_counted = getattr(ctx, "songs_counted", 0) + 1  # type: ignore[attr-defined]
    return result


def job_export(ctx: jobs.JobContext) -> str:
    with _session() as s:
        r = export_all(s, cfg())
    return (f"{r.playlists_written} playlists, {r.entries_written} entries, {r.missing_files} not downloaded yet, "
            f"{r.tags_updated} audio files retagged.")


def waits_for(job_id: int) -> str:
    """For the jobs panel: 'Waiting for VocaDB: 7 songs', the answers a running search still gets."""
    waits = collector.services(job_id)
    return "Waiting for " + ", ".join(f"{search_log.service_name(s)}: {_songs(n)}" for s, n in waits.items()) if waits else ""


def request_export() -> None:
    with _session() as s:
        pending = s.exec(select(Job).where(Job.kind == "export", Job.status == "queued")).first()
    if not pending:
        jobs.submit("export", "Export playlists", job_export)


def search_needs(tracks: list[Track], c: Config) -> list[str]:
    """The services a database search of these songs asks for sure, or nearly (outages.songs, the "Search anyway?"
    question). The others show up when a song needs them."""
    if not c.music_db_lookup:
        return []
    needs = ["deezer", "itunes", "musicbrainz", "images"]
    if c.acoustid_api_key.strip():
        needs.append("acoustid")
    if c.anime_lookup and any(t.category == "Anime" for t in tracks):
        needs += ["anisongdb", "anilist"]
    if any((artists := split_artists(t.artist)) and all(map(voices.is_voice, artists)) for t in tracks):
        needs.append("vocadb")
    if any((s := object_session(t)) is not None and videos.never_read(s, t) for t in tracks):
        needs.append("youtube")
    return needs


def _searched_songs(ctx: jobs.JobContext, track_ids: list[int], c: Config, refuse: bool = True, follow: bool = False):
    """outages.songs for a job that searches: a song that is Incomplete is searched again when the service is back. follow: it
    is a follow-up."""
    needs: list[str] = []
    if len(track_ids) > 1:
        with _session() as s:
            needs = search_needs(list(s.exec(select(Track).where(Track.id.in_(track_ids)))), c)

    def incomplete(tid: int) -> bool:
        with _session() as s:
            track = s.get(Track, tid)
            return track is not None and bool(track.incomplete)
    return outages.songs(ctx, track_ids, outages.SEARCH, needs, incomplete, refuse, collect=True, follow=follow)


def read_owners(only_unknown: bool = False) -> None:
    """Which imported YouTube playlists are your channel's (youtube_account.refresh_account), if you are signed in.
    only_unknown: only if that isn't known of one of them. Online: never with something unsaved in the database."""
    c = cfg()
    with _session() as s:
        links = _imported_playlists(s)
    if youtube_account.account(c) is None or (only_unknown and not youtube_account.owners_unknown(c, links)):
        return
    with contextlib.suppress(youtube_account.AccountError):  # signed out meanwhile
        youtube_account.refresh_account(c, links)


def job_import(ctx: jobs.JobContext, url: str, name: str) -> str:
    if not outages.ready(ctx, outages.PLAYLIST, ["youtube"]):
        return "Nothing was imported."
    with _session() as s:
        r = import_playlist(s, cfg(), url, name, progress=ctx.progress)
    read_owners(only_unknown=True)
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
    new_alive = [t for t in r.new_track_ids if t not in {*r.dead_track_ids, *r.restored_ids}]
    if new_alive and cfg().music_db_lookup:
        jobs.submit_tracks("check", f"Check {len(new_alive)} new songs against databases", job_check_db, new_alive,
                           False, "", "auto")
        msg += " Checking the new songs against music databases next."
    if r.new_video_ids:
        jobs.submit_tracks("check", f"Look up {len(r.new_video_ids)} songs with their new video", job_after_pick,
                           r.new_video_ids)
    request_export()
    request_normalize()
    check_duplicates()
    return msg


def auto_check() -> None:
    """At app start and when the Import page opens: the library folder, and the playlists not read for 6 hours.
    Quiet: not in the jobs panel; the number in the navigation bar and the list show what it found."""
    with _session() as s:
        waiting = s.exec(select(Job.id).where(Job.kind == "untracked", Job.status.in_(("queued", "running")))).first()
    if not waiting:
        jobs.submit("untracked", "Check audio files and YouTube playlists", job_check_untracked, True, quiet=True)
    check_duplicates()


def check_duplicates() -> None:
    """Compare the sound of all files in the background (at app start, when the Import page opens, after downloads and imports).
    Quiet, unless many files have to be listened to first. Names and database entries need no job."""
    with _session() as s:
        if s.exec(select(Job.id).where(Job.kind == "duplicates", Job.status == "queued")).first():
            return
        n = len(duplicates.without_sound(s, cfg()))
    jobs.submit("duplicates", f"Listen to {n} songs to find duplicates" if n else "Find duplicates", job_duplicates, quiet=n <= 5)


def job_duplicates(ctx: jobs.JobContext) -> str:
    with _session() as s:
        r = duplicates.check_sound(s, cfg(), ctx)
    msg = f"{r.files} audio files compared: {r.pairs or 'no'} pair{'' if r.pairs == 1 else 's'} with the same sound."
    return msg + (f" Couldn't be read: {', '.join(r.unreadable[:5])}." if r.unreadable else "")


def job_check_untracked(ctx: jobs.JobContext, only_due: bool = False) -> str:
    """"Check now": the library folder, then the YouTube playlists, against the database. Imports nothing. Signed in
    to YouTube: then every video through the API (`videos.check_with_account`; auto_check: once a day).
    only_due: only the playlists that weren't read lately (auto_check)."""
    c = cfg()
    with _session() as s:
        files, fixed = untracked.check_files(s, c, ctx.progress)
        r = untracked.check_playlists(s, c, ctx.progress, only_due)
        account_note = ""
        daily = not only_due or videos.account_check_due()
        read_owners(only_unknown=not daily)
        if youtube_account.account(c) and daily:
            ctx.progress(0, 1, "Every video, through your YouTube account")
            try:
                r.newly_dead += [n for n in videos.check_with_account(s, c) if n not in r.newly_dead]
                s.commit()
            except youtube_account.AccountError as e:
                s.rollback()
                account_note = f" The videos couldn't be checked through your YouTube account: {e}"
        waiting = untracked.count(s, c)
    if fixed:
        request_export()
    msg = f"{waiting} untracked songs to import." if waiting else "Everything is in the library."
    if files:
        msg += f" {files} audio files in the library folder belong to no song."
    if fixed:
        msg += f" The tags of {fixed} audio file{'' if fixed == 1 else 's'} were brought up to date."
    if r.newly_dead:
        msg += f" Newly unavailable: {', '.join(r.newly_dead[:10])}."
    if r.gone:
        msg += f" Invalid link (private or deleted), so a local playlist: {', '.join(r.gone[:5])}."
    if r.unread:
        msg += " Couldn't read: " + " | ".join(r.unread[:5])
    return msg + account_note


def _import_all(ctx: jobs.JobContext, things: list[tuple], playlist_ids: list[int], needs: list[str]) -> str:
    """Import [(name, its own playlists, do)] one by one; do(session, config, report, default category) makes the
    song. Each goes into its own playlists and the chosen ones; so does a song the library already has.
    needs: the services asked for sure (outages.songs)."""
    c, report, there, twins, failed, done = cfg(), ImportReport(), [], [], {}, 0
    for before, i in outages.songs(ctx, range(len(things)), outages.IMPORT, needs, again=lambda i: i in failed):
        name, own_playlists, do = things[i]
        failed.pop(i, None)
        ctx.progress(before, len(things), name)
        with _session() as s:
            into = [p for pid in dict.fromkeys([*own_playlists, *playlist_ids]) if (p := s.get(Playlist, pid))]
            try:
                try:
                    track = do(s, c, report, next((p.default_category for p in into if p.default_category), ""))
                    done += 1
                    searched_next = c.music_db_lookup and track.id not in report.restored_ids  # (compared then)
                    twin = untracked.same_names(s, track) \
                        if track.id in report.new_track_ids and not searched_next else None
                    if twin is not None:
                        twins.append(f"{twin.artist} - {twin.title}".strip(" -"))
                except AlreadyThere as e:
                    track = e.track
                    there.append(str(e))
                if track.id in (*report.new_track_ids, *report.new_video_ids):  # a file whose video is in your playlists
                    into += [p for p in untracked.youtube_playlists(s, track) if p not in into]
                for p in into:
                    add_to_playlist(s, p.id, track.id)
                s.commit()
            except Exception as e:  # noqa: BLE001 - the others go on
                s.rollback()
                logging.getLogger("libsync").warning("Import of %s failed", name, exc_info=True)
                failed[i] = f"{name}: {str(e)[:120]}"
    ctx.progress(len(things), len(things), "")
    with _session() as s:  # (a song whose import failed half-way was rolled back)
        known = set(s.exec(select(Track.id)))
    report.new_track_ids = [t for t in report.new_track_ids if t in known]
    msg = f"Imported {done} of {len(things)}."
    if there:
        msg += f" {len(there)} already in the library with an audio file (not imported again): {', '.join(there[:8])}."
    if twins:
        msg += " " + _twice(twins)
    if failed:
        msg += " Failed: " + " | ".join(list(failed.values())[:8])
    return msg + after_import(report)


def _twice(names: list[str]) -> str:
    return f"{len(names)} may be in the library twice now (the same names): {', '.join(names[:8])}."


def job_import_untracked(ctx: jobs.JobContext, row_ids: list[int], playlist_ids: list[int]) -> str:
    """"Import" on untracked songs: videos of your playlists and files in the library folder. A video and the file that
    names it are imported together."""
    things, files, paths = [], [], []
    conversion: Callable = lambda _path: None  # (set below, before the first song)
    with _session() as s:
        for video, file in untracked.songs_of(untracked.listed(s, cfg(), names=False), row_ids):
            entry = dict(video.row.entry) if video else None
            known = video.song.id if video and video.what == "removed" else None
            rel = file.row.key if file else ""

            def do(s, c, report, category, entry=entry, known=known, rel=rel):
                # the file first: the names in it are better than those of a video that is gone
                if rel and (entry is None or _readable(c.library_path / rel)):
                    if not (c.library_path / rel).exists():
                        raise FileNotFoundError("the file is gone")
                    return import_file(s, c, c.library_path / rel, report, category, rel, conversion(c.library_path / rel))
                return s.get(Track, known) if known else import_entry(s, c, entry, report, category)  # known: only back into its playlists
            first = (video or file).row
            things.append((first.title or first.key, list(video.row.playlist_ids) if video else [], do))
            files += [file.row.id] if file else []
            paths += [cfg().library_path / rel] if file else []
    with file_types.conversions(cfg(), paths) as conversion:
        msg = _import_all(ctx, things, playlist_ids, ["youtube"] if files else [])
    with _session() as s:  # an imported file leaves the list (it has its new name and place)
        c = cfg()
        waiting = {item.row.id for item in untracked.listed(s, c, names=False)}
        for row in s.exec(select(Untracked).where(Untracked.id.in_(files))):
            if row.id not in waiting or not (c.library_path / row.key).exists():
                s.delete(row)
        s.commit()
    return msg


def _readable(path: Path) -> bool:
    try:
        read_tags(path)
        return True
    except Exception:  # noqa: BLE001 - gone or damaged: its video is imported without it
        return False


def job_delete_untracked(ctx: jobs.JobContext, row_ids: list[int]) -> str:
    """"Delete" on untracked songs: videos out of their YouTube playlists, files into the Recycle Bin."""
    c, videos_, files, failed, theirs = cfg(), 0, 0, [], []
    read: dict[int, dict[str, list[str]]] = {}
    refused: dict[int, str] = {}
    youtube_says = ""  # YouTube can't be asked: it would refuse the other videos too
    left_over = list(row_ids)
    if len(row_ids) == 1:
        with _session() as s:
            row = s.get(Untracked, row_ids[0])
            video = row is not None and row.kind == "video"
        if video:
            connection.require()
    while left_over:
        row_id, i, no_sign_in, lost = left_over.pop(0), len(row_ids) - len(left_over), False, ""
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
                    theirs += [pl.name for pl in item.playlists if youtube_account.of_another_channel(c, pl.origin_url)]
                    left, problems = untracked.delete_video(s, c, item, read, refused)
                    videos_ += bool(left)
                    failed += [f"{name}: {' | '.join(problems)}"] if problems else []
                files += item.row.kind == "file"
                s.commit()
            except youtube_account.AccountError as e:
                s.rollback()
                no_sign_in = sign_in.ended(c)
                if not no_sign_in and len(row_ids) > 1 and not youtube_says and e.passing:
                    lost = str(e)
                elif not no_sign_in:
                    youtube_says = youtube_says or str(e)
                    failed.append(name if str(e) == "not tried" else f"{name}: {e}")
            except Exception as e:  # noqa: BLE001 - the others go on
                s.rollback()
                logging.getLogger("libsync").warning("%s couldn't be deleted", name, exc_info=True)
                failed.append(f"{name}: {str(e)[:120]}")
        if lost:  # (outside the session)
            if _no_connection(lost):
                if not outages.connection_back(ctx, len(left_over) + 1):
                    break
                read.clear()  # (what is in the playlists now isn't sure)
                left_over.insert(0, row_id)
            else:
                youtube_says = lost
                failed.append(f"{name}: {lost}")
        if no_sign_in:
            if not sign_in.ask(ctx, c):
                break
            read_owners()  # it may be another channel
            read.clear()
            refused.clear()
            left_over.insert(0, row_id)
    else:
        ctx.progress(len(row_ids), len(row_ids), "")
    parts = [f"{videos_} video{'' if videos_ == 1 else 's'} removed from YouTube playlists."] if videos_ else []
    parts += [f"{files} audio file{'' if files == 1 else 's'} deleted."] if files else []
    if failed:
        parts.append(f"Not deleted ({len(failed)}): " + " | ".join(failed[:8]))
    return (" ".join(parts) + left_alone(theirs)).strip() or ("" if ctx.status == "cancelled" else "Nothing left to delete.")


def job_import_files(ctx: jobs.JobContext, batch: str, playlist_ids: list[int]) -> str:
    """"Import" on files you picked: their copies (upload_file) are moved into the library."""
    folder = _batch_dir(batch)
    try:
        paths = sorted(p for p in folder.glob("*/*") if p.is_file())
        with file_types.conversions(cfg(), paths) as conversion:
            def do(s, c, report, category, path):
                return import_file(s, c, path, report, category, converted=conversion(path))
            things = [(path.name, [], functools.partial(do, path=path)) for path in paths]
            return _import_all(ctx, things, playlist_ids, ["youtube"] if any(map(asks_youtube, paths)) else [])
    finally:
        shutil.rmtree(folder, ignore_errors=True)


# What a check says about a song without an entry when every database is unreachable (the rest stays as it was).
OFFLINE_COLUMNS = ("db_status", "db_note", "db_dirty", "db_stale", "db_checked_at")


def run_check(s: Session, track: Track, c: Config, chosen: str = "", entry: musicdb.DbCandidate | None = None) -> str:
    """One database search of one song, with everything that goes with it: the names start from the video, and a
    database cover leaves with its entry. (The History: the action it is part of.) Returns the db_status."""
    had_entry = has_entry(track)
    columns = {f: copy.deepcopy(getattr(track, f)) for f in Track.model_fields if f != "id"}
    # Start from what the video says (hints and locked fields stay), never from the last answer.
    log = http.AskLog()
    with http.asking(log):
        videos.read_never_read(s, track, c, log)
        with http.step("names"):
            before = start_from_video(s, track, c, lookup=True)
        with http.step("entry"):
            status = check_track(s, track, c, accept=chosen, own=entry, log=log, had_entry=had_entry)
    if chosen and status == "matched" and track.db_id == chosen:
        track.data_approved = True  # you chose this entry: its names are yours too
    if status == "unavailable":
        # databases unreachable, or one of them and the others have no match for a song with an entry: the song stays
        # as it was (names, cover, the entry they came from); a song without an entry says that its check couldn't
        # be done
        offline = {f: getattr(track, f) for f in OFFLINE_COLUMNS}
        for f, v in columns.items():
            setattr(track, f, v)
        if not had_entry:
            for f, v in offline.items():
                setattr(track, f, v)
    elif before["series"] and not track.series and "anisongdb" in log.silent("names", "entry", "anime"):
        # the song search ('which anime is this song from?') was unreachable: keep the anime found before
        track.series, track.theme = before["series"], before["theme"]
    if status not in ("matched", "unavailable") and track.cover_source == "database":
        with http.asking(log), http.step("cover"):
            got = redetect_cover(s, track)  # the database cover belonged to the old match
        if got == "none" and log.silent("cover"):
            log.open.append("cover")
    if "cover" in log.open and track.cover_path and track.cover_source == "database" and \
            (columns["cover_source"], columns["db_cover_url"]) == ("database", track.db_cover_url):
        log.open.remove("cover")  # it has this very cover since the last search
    if status != "unavailable" and not track.cover_path and track.cover_source != "none" and "cover" not in log.open:
        with http.asking(log), http.step("cover"):  # nothing brought a cover: the video's thumbnail
            got = redetect_cover(s, track)
        if got == "none" and log.silent("cover"):
            log.open.append("cover")
    if log.silent("video"):  # also with an entry: the video might have said something else
        log.open.insert(0, "video")
    track.incomplete = search_log.pack(log, log.open, names_verified(track))
    collector.finish(bool(track.incomplete))  # an answer is missing: nothing of this is saved, the song comes again
    if status != "unavailable":
        track.db_edited = False  # your hints and locks have been searched with
    return status


def job_check_db(ctx: jobs.JobContext, track_ids: list[int], accept: bool = False, own: str = "", by: str = "you",
                 fresh: bool = False) -> str:
    """accept: use the doubtful entry each song has ("Use found DB Entry"), as if it had matched.
    own: "<entry id>|<store country>" of the entry you gave ("Add own DB Entry"): only that entry is judged.
    by: you | auto (LibSync searched on its own: after an import), for the History.
    fresh: the databases are asked again, not answered from the kept answers (Search DB of one song)."""
    if fresh:
        http.lift_pauses()  # you want to know now: a service that failed a moment ago is asked too
    with answers.fresh() if fresh else contextlib.nullcontext():
        return _job_check_db(ctx, track_ids, accept, own, by)


@dataclass
class _Checked:
    """What a search job found out about one song."""
    status: str              # its db_status | approved | "" (your entry couldn't be read)
    not_read: list[str]
    incomplete: bool = False
    song_search: bool = False  # incomplete, and AnisongDB's song search was off: it follows (services/follow_up.py)
    entry: int | None = None   # its History entry


def _job_check_db(ctx: jobs.JobContext, track_ids: list[int], accept: bool, own: str, by: str,
                  follows: dict[int, follow_up.Open] | None = None) -> str:
    """follows: a follow-up of these songs (job_follow_up)."""
    c, batch = cfg(), history.new_batch()
    key = "db_own" if own else "db_accept" if accept else "db_search"
    if not c.music_db_lookup:
        return "Database search is turned off in Settings."
    results: dict[int, _Checked] = {}  # (by song: one can be searched twice, outages.songs)
    opened = {tid: o.entry for tid, o in (follows or {}).items()}  # the entry a song's second search goes on with

    def check(s: Session, track: Track) -> _Checked:
        if track.user_approved and not own and not accept:
            # "Approve DB": you are done searching (your own entry, or using the found one, would still count)
            track.db_edited = False
            return _Checked("approved", [])
        not_read: list[str] = []
        join = opened.get(track.id)
        if join != history.last_entry(s, track.id):  # (you changed the song since)
            join = None
        with history.action(s, track, key, batch=batch, origin=by, join=join) as rec:
            status = _check_one(s, track, c, accept, own, not_read)
        sync_track_file(s, track, c)
        return _Checked(status, not_read, bool(status and track.incomplete),
                        bool(status) and search_log.lacks_song_search(track.incomplete), rec.row.id if rec.row else join)

    for done, tid in _searched_songs(ctx, track_ids, c, follow=bool(follows)):
        with jobs.track_scope("check", tid, ctx):
            result = for_song(ctx, done, len(track_ids), tid, check,
                              lambda t: f"{t.artist} - {t.title}".strip(" -"))
        if result is not None:
            results[tid], opened[tid] = result, result.entry
    twins = []
    if by == "auto":  # new songs: only now they have their names
        with _session() as s:
            for tid in track_ids:
                if (track := s.get(Track, tid)) is not None and untracked.same_names(s, track) is not None:
                    twins.append(f"{track.artist} - {track.title}".strip(" -"))
    counts = Counter(r.status for r in results.values() if r.status)
    unread = [text for r in results.values() for text in r.not_read]
    later: dict[int, follow_up.Open] = {}
    if not own and not accept:
        later = _follow(ctx, {tid: (r.entry, r.song_search) for tid, r in results.items() if r.incomplete}, len(track_ids), follows)
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    unread_note = "Couldn't read the database entry: " + " | ".join(unread[:5])
    if unread and not counts:
        return unread_note
    found = [(counts.get("matched", 0), "found"), (counts.get("doubt", 0), "unsure"), (counts.get("not_found", 0), "not found"),
             (counts.get("approved", 0), "skipped (DB approved)"),
             (sum(r.incomplete and tid not in later for tid, r in results.items()), "incomplete: search again later")]
    said = ", ".join(f"{n} {what}" for n, what in found if n)
    return ((f"{said}." if said else "" if later else "Nothing searched.") + (f" {unread_note}" if unread else "")
            + _follow_note(later) + (" " + _twice(twins) if twins else "")).strip()


def _follow(ctx: jobs.JobContext, open_: dict[int, tuple[int | None, bool]], total: int,
            follows: dict[int, follow_up.Open] | None = None) -> dict[int, follow_up.Open]:
    """Those of a job's Incomplete songs that are searched again by themselves (services/follow_up.py): AnisongDB's song search was
    off, or a database still owes an answer. Not one song you wait for, nor after you stopped.
    open_: {song: (its History entry, the song search was off)}. total: the job's songs."""
    if getattr(ctx, "status", "done") != "done" or not follows and total < 2:
        return {}
    later = {tid: follow_up.Open(entry, follows[tid].tries + 1 if follows and tid in follows else 0, off)
             for tid, (entry, off) in open_.items() if off or collector.lacks((ctx.job_id, tid))}
    later = {tid: o for tid, o in later.items() if follow_up.may_follow(o)}
    follow_up.add(later, http.song_search_until(), ctx.job_id)
    return later


def _follow_note(later: dict[int, follow_up.Open]) -> str:
    """' 12 songs follow at 04:24. 3 songs follow when VocaDB answers.'"""
    def songs(n: int) -> str:
        return f" {_songs(n)} follow{'s' if n == 1 else ''} "
    off = sum(o.song_search for o in later.values())
    return (f"{songs(off)}at {follow_up.clock(http.song_search_until())}." if off else "") \
        + (f"{songs(len(later) - off)}{follow_up.services() or 'in a moment'}." if len(later) > off else "")


def job_follow_up(ctx: jobs.JobContext, track_ids: list[int], songs: dict[int, follow_up.Open]) -> str:
    """The songs an earlier search left open (services/follow_up.py), searched again: nearly every answer is kept."""
    try:
        return _job_check_db(ctx, track_ids, False, "", "auto", songs)
    finally:
        follow_up.finished(track_ids)


def start_follow_up(songs: dict[int, follow_up.Open]) -> None:
    """Their time has come: those that still need it (not approved, deleted or searched since, or in another job)."""
    def needs_it(t: Track) -> bool:
        return search_log.lacks_song_search(t.incomplete) if songs[t.id].song_search else bool(t.incomplete)
    with _session() as s:
        ids = [t.id for t in s.exec(select(Track).where(Track.id.in_(list(songs))).order_by(Track.id))
               if not t.user_approved and needs_it(t) and not jobs.pending_for(t.id)]
    if ids:
        jobs.submit_tracks("check", f"Finish the search of {_songs(len(ids))}", job_follow_up, ids, {i: songs[i] for i in ids})
    follow_up.finished([i for i in songs if i not in ids])


follow_up.start = start_follow_up


def _fetch_own_entry(track: Track) -> musicdb.DbCandidate | None:
    """The song's entry read again by its id, from the iTunes store it was found in ("iTunes JP")."""
    return musicdb.fetch_entry(track.db_id, track.db_source.rpartition(" ")[2]
                               if track.db_source.startswith("iTunes ") else "US")


def _check_one(s: Session, track: Track, c: Config, accept: bool, own: str, unread: list[str]) -> str:
    """job_check_db for one song: its db_status, "" if your entry couldn't be read (in `unread`)."""
    chosen = track.db_id if accept and track.db_status == "doubt" else ""
    entry = None
    if own:
        own_id, _, country = own.partition("|")
        try:
            entry = musicdb.fetch_entry(own_id, country or "US")
        except Exception as e:  # noqa: BLE001
            unread.append(f"{own_id}: {str(e)[:120]}")
            return ""
        if entry is None:
            unread.append(f"{own_id}: the database has no such entry")
            return ""
        # your entry replaces whatever the song had: an approval without entry, a "wrong" mark on it
        track.user_approved = False
        track.db_rejected = [x for x in (track.db_rejected or []) if x != entry.id]
    elif chosen:
        track.user_approved = False
        try:  # exactly that entry, read by its id (a new search might not find it again)
            entry = _fetch_own_entry(track)
        except Exception:  # noqa: BLE001 - unreachable: the search below may still find it
            entry = None
    return run_check(s, track, c, chosen, entry)


def job_covers(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    """"Automatic Cover" for several songs."""
    c, batch = cfg(), history.new_batch()
    got: dict[int, str] = {}

    def cover(s: Session, track: Track) -> str:
        with history.action(s, track, "cover_auto", batch=batch):
            found = redetect_cover(s, track, force=True)
        sync_track_file(s, track, c)
        return found

    for done, tid in outages.songs(ctx, track_ids, outages.COVERS, ["images"], refuse=False):  # (one: its cover may be kept)
        with jobs.track_scope("covers", tid, ctx):
            got[tid] = for_song(ctx, done, len(track_ids), tid, cover) or "none"
    ctx.progress(len(track_ids), len(track_ids), "")
    counts, left = Counter(got.values()), ""
    if n := counts["failed"]:
        left = (" No internet connection: " if connection.offline(sure=True) else " Cover images did not respond: ") \
            + f"{_songs(n)} kept the cover as it was."
    return f"{len(got) - counts['none'] - counts['failed']} of {len(track_ids)} songs got their cover.{left}"


def data_not_automatic(track: Track) -> bool:
    """"Automatic Data" would change something: a field is your hint. A year you gave stays where no entry has one."""
    return bool(_not_automatic(track))


def _not_automatic(track: Track) -> list[str]:
    return [f for f in track.hinted_fields or [] if track.is_hinted(f) and (f != "year" or track.db_id)]


def fill_data(s: Session, track: Track) -> None:
    """"Automatic Data": your hints make way for the automatic values (naming.reset_field): the last search's, else what
    the video says. Locked fields stay; a year you gave stays without an entry (only an entry has one). Nothing is
    asked online."""
    changed = [reset_field(s, track, f, cfg()) for f in _not_automatic(track)]
    if any(changed):
        track.data_approved = False  # the approval was for other names


def rename_all() -> None:
    """The naming changed, or a power cut interrupted the renaming (files that have their new name are left alone)."""
    jobs.submit("rename", "Rename audio files to the new naming", job_rename_all)


def job_rename_all(ctx: jobs.JobContext) -> str:
    """After the folder/file name settings changed: move every downloaded file to its new name."""
    c = cfg()
    with _session() as s:
        ids = [f.track_id for f in s.exec(select(AudioFile))]
    for i, tid in enumerate(ids, start=1):
        with _session() as s:
            ctx.progress(i - 1, len(ids), "")
            track = s.get(Track, tid)
            if track is not None:  # (deleted meanwhile)
                sync_track_file(s, track, c)
                s.commit()
    request_export()
    return f"Renamed {len(ids)} audio files to the new naming."


def job_check_videos(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    """"Check Video": ask YouTube about each song's sources (one call each). A video that is gone and was never seen
    alive gets its details from the Wayback Machine, and the song its names from them."""
    c = cfg()
    results: dict[int, tuple[list[str], int]] = {}  # (by song: one can be asked about twice, outages.songs)

    def check(s: Session, track: Track) -> tuple[list[str], int, str]:
        """(labels to count, sources YouTube gave no answer about, the title found in the Wayback Machine)"""
        labels, silent, recovered = [], 0, ""
        for src in s.exec(select(Source).where(Source.track_id == track.id, Source.rejected == False,  # noqa: E712
                                               Source.suggested == False)).all():  # noqa: E712
            state = videos.check_video(s, src, c)
            if state is None:
                silent += 1
            elif src.id == track.preferred_source_id or len(track_ids) == 1:
                labels.append(videos.video_label(src))
            if state in DEAD_STATES and not src.title:  # what it was, from the Wayback Machine
                try:
                    found = videos.recover_from_archive(s, src)
                except http.ProviderDown:
                    found = False
                if found and videos.is_placeholder(track):
                    recovered = recovered or src.title
        return labels, silent, recovered

    def names(s: Session, track: Track) -> None:
        with history.action(s, track, "video_check"):
            if c.music_db_lookup:
                run_check(s, track, c)  # names from the recovered title, then the databases
            else:
                start_from_video(s, track, c, lookup=True)
        sync_track_file(s, track, c)

    for done, tid in outages.songs(ctx, track_ids, outages.VIDEOS, ["youtube"]):
        with jobs.track_scope("videos", tid, ctx):
            result = for_song(ctx, done, len(track_ids), tid, check)  # YouTube, the Wayback Machine: replay units
            if result is None:
                continue
            labels, silent, recovered = result
            results[tid] = labels, silent
            if recovered:
                for_song(ctx, done, len(track_ids), tid, names,
                         lambda _t: f"{recovered}: searching the databases for its names…")
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    counts = Counter(label for labels, _silent in results.values() for label in labels)
    no_answer = sum(silent for _labels, silent in results.values())
    msg = f"Checked {len(results)} songs: " + ", ".join(f"{n} {label}" for label, n in sorted(counts.items()))
    if no_answer:
        msg += f". YouTube gave no answer for {no_answer} (try again later)"
    return msg + "."


_found_note: dict[int, str] = {}  # track id -> what its last search for sources said (the source window shows it)


def job_find_sources(ctx: jobs.JobContext, track_ids: list[int], more: bool = False) -> str:
    """"Find another source", for one song or the selected ones (Actions box): search YouTube for each song that has no
    other source to show yet. Nothing is chosen: the sources wait for you in the song's source window, and
    job_compare_sources gets them ready. more ("Find more sources"): also for a song that has some; they stay."""
    c = cfg()
    results: dict[int, str] = {}
    ready, handed_on, limit = [], False, ""

    def find(s: Session, track: Track) -> tuple[str, str, bool]:
        """(the song's title, what was found in words, whether it has sources to show)"""
        have = videos.alternatives(s, track)
        videos.retry_failed(s, have)
        try:
            what = (f"{len(have)} alternative source{'' if len(have) == 1 else 's'} already there" if have and not more
                    else videos.find_sources(s, track, c))
        except yt_dlp.utils.DownloadError as e:
            what = f"YouTube search failed: {str(e)[:120]}"
        s.commit()
        return track.title, what, bool(videos.alternatives(s, track))

    for done, tid in outages.songs(ctx, track_ids, outages.SOURCES, ["youtube"]):
        with jobs.track_scope("videos", tid, ctx):
            try:
                result = for_song(ctx, done, len(track_ids), tid, find)  # the YouTube search: a replay unit
            except http.LimitReached:
                limit = "YouTube's daily budget is used up: try again tomorrow"
                continue
            if result is None:
                continue
            title, what, has_sources = result
            _found_note[tid] = what
            if has_sources and tid not in ready:
                ready.append(tid)
            if done == len(track_ids) - 1 and ready:  # (before this song's "videos" mark ends: its window knows it goes on)
                _compare_sources(ready)
                handed_on = True
            results[tid] = f"{title}: {what}"
    if ready and not handed_on:
        _compare_sources(ready)
    ctx.progress(len(track_ids), len(track_ids), "")
    return " | ".join([*list(results.values())[:8], *([limit] if limit else [])])


def _compare_sources(track_ids: list[int]) -> None:
    ids = [tid for tid in track_ids if "sound" not in jobs.pending_for(tid)]
    if ids:
        of = "1 song" if len(ids) == 1 else f"{len(ids)} songs"
        jobs.submit_tracks("sound", f"Get the alternative sources of {of} ready", job_compare_sources, ids)


def job_compare_sources(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    """The sources of the source window, in the background: the audio of the first is fetched so that it can play at
    once, then their thumbnails are saved (the cover of the one you choose; the window itself never waits for them). If the song has a file, they are all fetched and compared with it. No database session is open meanwhile:
    you may choose or skip sources while this runs."""
    c, compared = cfg(), 0
    for i, tid in enumerate(track_ids):
        with jobs.track_scope("sound", tid, ctx):
            with _session() as s:
                track = s.get(Track, tid)
                if track is None:
                    continue
                title, used = track.title, track.preferred_source_id
                ids = [x.id for x in videos.alternatives(s, track)]
            mine, first = None, True
            for n, source_id in enumerate(ids):
                ctx.progress(i, len(track_ids), f"{title}: source {n + 1} of {len(ids)}")
                with _session() as s:
                    track, src = s.get(Track, tid), s.get(Source, source_id)
                    if track is None or track.preferred_source_id != used:
                        break  # you chose one
                if src is None or src.rejected or not (first or videos.uncompared(src)):
                    continue
                if first:
                    first = False
                    try:
                        videos.fetch_preview(src, c)
                    except Exception:  # noqa: BLE001 - the window says so
                        logging.getLogger("libsync").info("No preview of %s", src.url, exc_info=True)
                    with _session() as s:
                        videos.save_thumbnails(s, [x for x in map(lambda i: s.get(Source, i), ids) if x is not None])
                    with _session() as s:
                        mine = videos.own_sound(s, s.get(Track, tid) or track, c)
                    if mine is None:
                        break  # nothing to compare with: the others are fetched when they are shown
                if not videos.uncompared(src):
                    continue
                sound, note = videos.compare_sound(src, c, mine)
                with _session() as s:
                    src = s.get(Source, source_id)
                    if src is not None:  # (discarded when you chose another one)
                        src.sound_match, src.sound_note = sound, note
                        s.add(src)
                        s.commit()
                        compared += sound is not None
    ctx.progress(len(track_ids), len(track_ids), "")
    return f"Compared {compared} sources with the song's audio file." if compared else "Ready."


def job_download(ctx: jobs.JobContext, track_ids: list[int], again: bool = False) -> str:
    """again: "Re-download", also songs with a file (it goes to the History, for Undo). While a song is converted the next one
    is downloaded (services/beside.py)."""
    c = cfg()
    ok, failed, skipped = 0, {}, {}
    titles: dict[int, str] = {}
    batch = history.new_batch() if again and len(track_ids) > 1 else ""

    def finish(tid: int, fetched: Fetched | None, converted: Callable[[], Path]) -> None:
        """fetched None: it has its file already."""
        nonlocal ok
        try:
            with _session() as s:
                track = s.get(Track, tid)
                if track is None:  # deleted meanwhile
                    return
                with history.action(s, track, "download", batch=batch):
                    if fetched is not None:
                        file_song(s, track, c, fetched, converted(), force=again, to_bin=True)
                    if c.acoustid_api_key.strip():
                        might_be_found_now(s, track)  # "Not in DB" by its name: the next search can listen to the file
                s.commit()
                ok += 1
        except Overtaken as e:
            skipped[tid] = f"{titles[tid]}: {e}"
        except Exception as e:  # noqa: BLE001
            failed[tid] = f"{titles[tid]}: {str(e)[:120]}"

    with beside.Work(ctx, convert, finish, Fetched.drop) as work:
        for done, tid in outages.songs(ctx, track_ids, outages.DOWNLOAD, ["youtube"], again=lambda tid: tid in failed):
            failed.pop(tid, None)
            with work.opening("download", tid) as song:
                with _session() as s:
                    track = s.get(Track, tid)
                    if track is None:  # deleted while the job waited
                        continue
                    titles[tid] = track.title
                    work.at(done, len(track_ids), f"{track.artist} - {track.title}")
                    try:
                        fetched = fetch_song(s, track, c, force=again)
                    except Exception as e:  # noqa: BLE001
                        failed[tid] = f"{track.title}: {str(e)[:120]}"
                        continue
                if fetched is None:
                    finish(tid, None, Path)
                else:
                    song.give(fetched)
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    request_normalize()
    check_duplicates()
    msg = f"Downloaded {ok}/{len(track_ids)}."
    if skipped:
        msg += " Skipped: " + " | ".join(list(skipped.values())[:8])
    if failed:
        msg += " Failed: " + " | ".join(list(failed.values())[:8])
    return msg


def job_convert(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    """"Convert to …": the songs' files are encoded to the library's type, from a copy beside the job. Offline. The old file goes to
    the History (kept, or downloaded again: history.keep_file)."""
    c = cfg()
    if not ffmpeg_available(c):
        raise DownloadError(file_types.NO_FFMPEG)
    ffmpeg, ok, problems = file_types.ffmpeg_path(c), 0, []
    label, batch = ACTION_NAMES["convert"].format(type=c.audio_format), history.new_batch() if len(track_ids) > 1 else ""

    def work(job: tuple[Path, str, tuple]) -> Path:
        return file_types.convert(ffmpeg, job[0], job[0].with_name(f"converted.{c.audio_format}"), c.normalize)

    def finish(tid: int, job: tuple[Path, str, tuple], converted: Callable[[], Path]) -> None:
        nonlocal ok
        _copy, title, was = job
        try:
            with _session() as s:
                track = s.get(Track, tid)
                if track is None:  # deleted meanwhile
                    return
                f = audio_file_for(s, tid)
                if f is None or (f.source_id, f.format) != was:
                    raise Overtaken("its audio file was replaced meanwhile")
                with history.action(s, track, "convert", batch=batch, label=label):
                    put_file(s, track, c, converted(), f.source_id, to_bin=True, converted_from=file_types.type_of(f))
                s.commit()
                ok += 1
        except Exception as e:  # noqa: BLE001 - the others go on
            problems.append(f"{title}: {str(e)[:120]}")

    with beside.Work(ctx, work, finish, lambda job: shutil.rmtree(job[0].parent, ignore_errors=True)) as at_work:
        for done, tid in enumerate(track_ids):
            with at_work.opening("convert", tid) as song, _session() as s:
                track, f = s.get(Track, tid), audio_file_for(s, tid)
                if track is None or not file_exists(c, f) or not file_types.convertible(file_types.type_of(f), c):
                    continue  # (changed while the job waited)
                at_work.at(done, len(track_ids), f"{track.artist} - {track.title}")
                path, staging = c.library_path / f.path, local_dir() / "staging" / str(tid)
                try:
                    if safe_files.in_use(path):
                        raise DownloadError(IN_USE)
                    shutil.rmtree(staging, ignore_errors=True)
                    staging.mkdir(parents=True)
                    shutil.copyfile(path, staging / f"old{path.suffix}")  # (the song's own file stays free: tags, renames)
                except (OSError, DownloadError) as e:
                    problems.append(f"{track.title}: {str(e)[:120]}")
                    continue
                song.give((staging / f"old{path.suffix}", track.title, (f.source_id, f.format)))
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    request_normalize()
    check_duplicates()
    return f"Converted {ok}/{len(track_ids)} to {c.audio_format}." + (f" Failed: {' | '.join(problems[:8])}" if problems else "")


# ---------------- normalizing ----------------

def request_normalize(asked: bool = False) -> None:
    """After songs got files: those nobody has looked at (services/normalize.py), if the setting is on. Without ffmpeg only if
    asked, so the job says why it can't."""
    c = cfg()
    if not c.normalize or not (asked or ffmpeg_available(c)):
        return
    with _session() as s:
        if s.exec(select(Job.id).where(Job.kind == "normalize", Job.status == "queued")).first():
            return
        n = len(normalize.due(s, c))
    if n:
        jobs.submit("normalize", f"Normalize {_songs(n)}", job_normalize)


def job_normalize(ctx: jobs.JobContext) -> str:
    """Every song that wasn't looked at yet: its file is measured (a copy, beside the job), then changed."""
    c, counts, problems = cfg(), Counter(), []
    if not ffmpeg_available(c):
        raise DownloadError(file_types.NO_FFMPEG)
    with _session() as s:
        track_ids = normalize.due(s, c)

    def finish(tid: int, copy: Path, looked: Callable[[], tuple[int, int]]) -> None:
        with _session() as s:
            track, f = s.get(Track, tid), audio_file_for(s, tid)
            if track is None or f is None or not cfg().normalize:  # (deleted, or turned off meanwhile)
                return
            title = track.title
            try:
                steps, sound = looked()
                normalize.change(s, c, track, f, steps, normalize.DONE, sound)
                s.commit()
                counts[bool(steps)] += 1
            except GainError as e:  # it will never work with this file
                s.rollback()
                f = audio_file_for(s, tid)
                f.gain_state = str(e)
                s.add(f)
                s.commit()
                problems.append(f"{title}: {e}")
            except Exception as e:  # noqa: BLE001 - the others go on; this one is tried again with the next ones
                s.rollback()
                problems.append(f"{title}: {str(e)[:120]}")

    def drop(copy: Path) -> None:
        shutil.rmtree(copy.parent, ignore_errors=True)

    with beside.Work(ctx, normalize.look(file_types.ffmpeg_path(c)), finish, drop, at_once=4, ahead=8) as at_work:
        for done, tid in enumerate(track_ids):
            if not cfg().normalize:
                break
            with at_work.opening("normalize", tid) as song, _session() as s:
                track, f = s.get(Track, tid), audio_file_for(s, tid)
                if track is None or f is None or f.gain_state or not file_exists(c, f):
                    continue
                at_work.at(done, len(track_ids), f"{track.artist} - {track.title}")
                folder = local_dir() / "staging" / "normalize" / str(tid)
                try:
                    shutil.rmtree(folder, ignore_errors=True)
                    folder.mkdir(parents=True)
                    shutil.copyfile(c.library_path / f.path, folder / f"song{Path(f.path).suffix}")  # (the song's own file stays free: tags, renames)
                except OSError as e:
                    problems.append(f"{track.title}: {str(e)[:120]}")
                    continue
                song.give(folder / f"song{Path(f.path).suffix}")
    ctx.progress(len(track_ids), len(track_ids), "")
    said = [f"{n} {what}" for n, what in ((counts[True], "normalized"), (counts[False], "fit already")) if n]
    return (f"{', '.join(said)}." if said else "Nothing changed.") + (f" Failed: {' | '.join(problems[:8])}" if problems else "")


def job_normalize_back(ctx: jobs.JobContext) -> str:
    """The setting was turned off: every song as loud as it came."""
    c, ok, problems = cfg(), 0, []
    with _session() as s:
        track_ids = normalize.changed(s, c)
    for done, tid in enumerate(track_ids):
        if cfg().normalize:  # (on again)
            break
        with jobs.track_scope("normalize", tid, ctx), _session() as s:
            track, f = s.get(Track, tid), audio_file_for(s, tid)
            if track is None or f is None or not normalize.is_changed(f) or not file_exists(c, f):
                continue
            ctx.progress(done, len(track_ids), f"{track.artist} - {track.title}")
            title = track.title
            try:
                normalize.change(s, c, track, f, None, "")
                s.commit()
                ok += 1
            except Exception as e:  # noqa: BLE001 - the others go on
                s.rollback()
                problems.append(f"{title}: {str(e)[:120]}")
    ctx.progress(len(track_ids), len(track_ids), "")
    return f"{_songs(ok)} as loud as before." + (f" Failed: {' | '.join(problems[:8])}" if problems else "")


def normalize_view(session: Session) -> dict:
    """The setting's box on the Settings page, and what its tick box asks."""
    c = cfg()
    todo, done = len(normalize.due(session, c)), len(normalize.changed(session, c))
    busy = session.exec(select(Job.id).where(Job.kind == "normalize", Job.status.in_(("queued", "running")))).first() is not None
    ask = Markup("")
    if not c.normalize and todo:
        ask = Markup(" data-confirm-tick=\"{}\" data-confirm=\"\"").format(json.dumps(
            {"title": f"Normalize {_songs(todo)}?", "text": "They become equally loud. You can take it back at any time.", "note": "", "ok": "Normalize", "options": []}))
    elif c.normalize and done:
        ask = confirm_attrs("Turn off Normalize?", "New songs keep the loudness they come with.", "", "Turn off",
                            [confirm_option("take_back", f"Also take it back for {_songs(done)}", ticked=True)]) + Markup(" data-confirm-adds")
    return {"on": c.normalize, "todo": todo, "busy": busy, "ask": ask}


@app.get("/settings/normalize", response_class=HTMLResponse)
def settings_normalize(request: Request, session: SessionDep):
    return render(request, "_normalize.html", **normalize_view(session))


@app.post("/settings/normalize", response_class=HTMLResponse)
def set_normalize(request: Request, session: SessionDep, on: Annotated[bool, Form()], take_back: Annotated[bool, Form()] = False):
    """The setting; on: also starts with the songs nobody has looked at yet."""
    c = cfg()
    c.normalize = on
    save_config(c)
    if on:
        request_normalize(asked=True)
    elif take_back and (n := len(normalize.changed(session, c))):
        jobs.submit("normalize", f"Take back Normalize for {_songs(n)}", job_normalize_back)
    return settings_normalize(request, session)


# ---------------- view helpers ----------------

def track_view(session: Session, c: Config, track: Track) -> dict:
    return track_views(session, c, [track])[0]


def _shared(session: Session, c: Config) -> dict:
    """What is the same for every row: duplicates, cookies, Deno (a search of PATH: 5 ms)."""
    return {"dups": duplicates.find(session), "cookies_set": has_cookies(c), "deno": tools.deno_path() is not None,
            "restorable": file_types.restorable(session, c)}


def track_views(session: Session, c: Config, tracks: list[Track]) -> list[dict]:
    """The rows of these songs: what each needs is read for all of them at once (services/rows.py)."""
    pre, shared = rows_service.prefetch(session, tracks), _shared(session, c)
    return [_track_view(session, c, t, pre, shared) for t in tracks]


def _light_view(session: Session, c: Config, track: Track, pre: rows_service.Prefetch, shared: dict,
                filename: bool = True) -> dict:
    """What the filters, their counts and the sorting need (QUICK_FILTERS, FILTERS, SORT_KEYS): no row is built for it.
    filename: also the file name (sorting by it; the name a song not downloaded will get takes a moment)."""
    src = pre.preferred_source(session, track)
    f = pre.files.get(track.id)
    has_file = file_exists(c, f)
    dead = src is not None and not src.alive
    missing, left = untracked.mismatch(session, src, pre.playlists[track.id], pre.places.get(track.id, {}))
    age = src is not None and src.video_state == "age"
    cookies = shared["cookies_set"] and shared["deno"]  # an 18+ video can be downloaded
    local_only = track.local_only and has_file
    missing_lists = missing  # (where "Remove local only mark" can add it again)
    if local_only:  # no video is wanted: only where one is left is worth a word (the Import page lists it)
        missing, left = [], _lists_with(pre.all_playlists, pre.places.get(track.id, {}))
    # The state labels the row shows (keys of FILTERS; "" for the plain green ones): the Video part's first.
    video = ("localonly" if local_only else (src.video_state if src.video_state in DEAD_STATES else "gone") if dead
             else "novideo" if src is None else ("" if cookies or has_file else "age") if age
             else "unchecked" if videos.unchecked(src) else "notinpl" if missing else "stillinpl" if left else "")
    # Downloaded and only in local playlists: the label stays, green and dashed, and is nothing to resolve
    lists = pre.playlists[track.id]
    quiet = video in QUIET and has_file and not left and bool(lists) and all(pl.only_here for pl in lists)
    # Its file isn't of the library's type: what can be done about it (nothing: the label is green and dashed)
    other_type = file_types.type_of(f) if has_file and file_types.type_of(f) != c.audio_format else ""
    no_download = ("the song has no video" if src is None else "the video is gone" if dead
                   else "its video is 18+ (Settings → Setup: YouTube cookies and Deno)" if age and not cookies else "")
    convertible, restore = bool(other_type) and file_types.convertible(other_type, c), shared["restorable"].get(track.id)
    stuck = bool(other_type and no_download and not convertible and not restore)
    labels = {video, _db_label(track), "data" if track.data_conflict else "", _cover_label(track), "format" if other_type else "",
              "dup" if shared["dups"].get(track.id) else "", *_mark_labels(track)} - {""}
    return {
        "t": track, "src": src, "file": f, "has_file": has_file, "dead": dead, "age": age, "cookies": cookies,
        "other_type": other_type, "convertible": convertible, "restore": restore, "no_download": no_download, "stuck": stuck,
        "local_only": local_only, "quiet": quiet, "labels": labels, "missing_lists": missing_lists,
        "missing": [p.name for p in missing],  # YouTube playlists of the song that don't have its video
        "left": [p.name for p in left],  # YouTube playlists that have the video, but not the song in LibSync (local only: all that have it)
        # Downloaded: the real file name. Not yet: the name it *will* get (same template).
        "filename": (Path(f.path).name if has_file else render_relative_path(track, c, c.audio_format).name)
        if filename else "",
        "unresolved": bool((labels - ({video} if quiet else set()) - ({"format"} if stuck else set())) & UNRESOLVED),
        "playlists": [p.name for p in pre.playlists[track.id]],
        "duplicates": [(other, d) for d in shared["dups"].get(track.id, []) if (other := session.get(Track, d.other))],  # (gone: merged meanwhile)
    }


def _lists_with(playlists: dict[int, Playlist], places: dict[str, list[int]]) -> list[Playlist]:
    """The YouTube playlists that have one of the song's videos (places: untracked.on_youtube), by name."""
    found = {pid: playlists[pid] for ids in places.values() for pid in ids if pid in playlists}
    return sorted((pl for pl in found.values() if pl.origin_url), key=lambda pl: pl.name.lower())


def _db_label(track: Track) -> str:
    """The Database part's state label as a key of FILTERS ("" for Database)."""
    if track.user_approved:
        return "dbapproved"
    if track.incomplete:
        return "incomplete"
    if track.db_dirty or track.db_status in ("", "unavailable"):
        return "search"
    if track.db_status == "matched":
        return ""
    return "unsure" if track.db_status == "doubt" else "notindb"


def _mark_labels(track: Track) -> set[str]:
    """What you hinted and locked, as keys of FILTERS. newmarks: since the last search (`db_edited`); not for a song with
    an approved DB, which no search would take out of the filter again."""
    return {"locked" if track.locked_fields else "", "hinted" if any(map(track.is_hinted, track.hinted_fields or [])) else "",
            "newmarks" if track.db_edited and not track.user_approved else ""}


def can_approve_db(track: Track) -> bool:
    """"Approve DB" is for songs you could still search for: Search DB, Not in DB, Incomplete. An entry that was found is
    used, removed or marked as wrong instead."""
    return _db_label(track) in ("search", "notindb", "incomplete")


def _cover_label(track: Track) -> str:
    """The Cover part's state label as a key of FILTERS ("" for the entry's cover)."""
    if not track.cover_path:
        return "nocover" if track.cover_source == "none" else "missingcover"
    return {"database": "", "manual": "mycover", "file": "filecover"}.get(track.cover_source, "thumbnail")


def _track_view(session: Session, c: Config, track: Track, pre: rows_service.Prefetch, shared: dict) -> dict:
    r = _light_view(session, c, track, pre, shared)
    src, dead = r["src"], r["dead"]
    pending = jobs.pending_for(track.id)
    places = pre.places[track.id]
    return {
        **r,
        "pending": bool(pending), "db_queued": "check" in pending, "entry_queued": "entry" in pending, "cover_queued": "covers" in pending,
        "queued": "download" in pending, "converting": "convert" in pending, "video_queued": "videos" in pending, "at_work": bool({"youtube", "delete"} & pending),
        # the Video part: its label (Video, Video gone, Blocked here, Members only, 18+), other sources found
        "video": videos.video_label(src),
        "cookies_set": shared["cookies_set"], "deno": shared["deno"],
        "suggested": pre.alternatives(track, src),
        "search_url": search_url((videos.search_queries(session, track) or [track.title])[0])
        if src is None or not videos.usable(src) else "",
        "replacement": src is not None and src.replacement, "unchecked": videos.unchecked(src),
        # ids of the YouTube playlists with one of the song's videos, and of those with the one in use
        "on_lists": _lists_with(pre.all_playlists, places),
        "on_youtube": {pid for ids in places.values() for pid in ids},
        "video_in": places.get(src.external_id, []) if src is not None else [],
        # YouTube playlists where the song's video can take the old one's place
        "swap_in": [p for p, _old in untracked.replaceable(session, track, src)]
        if r["missing"] and src is not None and not dead and src.platform == "youtube" else [],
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
    with safe_files.all_or_nothing():
        sync_track_file(session, track, cfg())
        session.commit()
    request_export()


# ---------------- library ----------------

# The library's filter (docs/ui.md#library-filters): `status` is one of QUICK_FILTERS, or keys of FILTERS joined by commas.
QUICK_FILTERS = {
    "": ("All songs", lambda r: True),
    "fix": ("Unresolved state", lambda r: r["unresolved"]),
    "missing": ("Not downloaded", lambda r: not r["has_file"] and not r["dead"]),
}
# The Filter dropdown: part of the song -> state labels (_light_view: "labels").
FILTERS = {
    "Video": {"gone": "Video gone", "blocked": "Blocked here", "members": "Members only",
              "age": "18+ (can't download)", "novideo": "No Video", "unchecked": "Couldn't verify", "localonly": "Local only",
              "notinpl": "Not in playlist", "stillinpl": "Still in playlist"},
    "Database": {"search": "Search DB", "unsure": "Unsure DB", "notindb": "Not in DB", "incomplete": "Incomplete", "dbapproved": "DB approved"},
    "Data": {"data": "Unsure Data"},
    "Cover": {"missingcover": "Missing Cover", "filecover": "File Cover", "thumbnail": "Thumbnail", "mycover": "My Cover",
              "nocover": "No Cover"},
    "Audio File": {"format": "Format"},
    "Hints and locks": {"locked": "Locked", "hinted": "Hinted", "newmarks": "Unsearched hints / locks"},
    "Other": {"dup": "Possible duplicate"},
}
FILTER_ICONS = {"locked": ("lock",), "hinted": ("lightbulb",), "newmarks": ("lock", "lightbulb")}  # as the fields show them
FILTER_TIPS = {"newmarks": "Title, artist, series, Info or version hinted or locked since the song's last search. "
                           "Select them and use Search DB; a search takes them out of this filter."}
FILTER_TIPS["format"] = "The song's audio file doesn't have the file type chosen in Settings."
FILTER_NAMES = {key: name for part in FILTERS.values() for key, name in part.items()}
# One tick for several state labels (they are listed under it).
FILTER_GROUPS = {
    "inaccessible": ("Video inaccessible", ("gone", "blocked", "members", "age")),
    "nodb": ("No confirmed DB entry", ("search", "unsure", "notindb")),
}
UNRESOLVED = {"gone", "blocked", "members", "age", "novideo", "search", "incomplete", "unsure", "notindb", "data", "missingcover", "filecover", "unchecked",
                 "notinpl", "stillinpl", "format", "dup"}
QUIET = {*DEAD_STATES, "novideo", "unchecked"}  # Video labels that don't matter in local playlists (_light_view)
_OLD_STATUS = {"check": "fix", "review": "fix", "dead": "inaccessible,novideo", "rec": "notinpl,stillinpl,dup"}  # links from before


def filter_keys(status: str) -> list[str]:
    """The state labels a `status` picks, in the dropdown's order ([]: one of QUICK_FILTERS)."""
    chosen = set()
    for key in _OLD_STATUS.get(status, status).split(","):
        chosen.update(FILTER_GROUPS[key][1] if key in FILTER_GROUPS else (key,))
    return [key for key in FILTER_NAMES if key in chosen]


def clean_status(status: str) -> str:
    """`status` as the page's links have it ("" for what isn't known)."""
    status = _OLD_STATUS.get(status, status)
    return status if status in QUICK_FILTERS else ",".join(filter_keys(status))


def filter_words(keys: list[str]) -> list[str]:
    """The chosen labels in words, a whole group by its name."""
    words, left = [], list(keys)
    for name, group in FILTER_GROUPS.values():
        if set(group) <= set(left):
            words.append(name)
            left = [k for k in left if k not in group]
    return words + [FILTER_NAMES[k] for k in left]


PAGE_ROWS = 150  # rows built at a time: the page comes with these, the next ones load while you scroll


@dataclass
class LibraryList:
    songs: list[dict]  # the current filter's songs in display order: _light_view, no rows built
    counts: dict[str, int]  # songs per key of QUICK_FILTERS, FILTERS and FILTER_GROUPS
    pre: rows_service.Prefetch
    shared: dict

    def rows(self, session: Session, c: Config, offset: int, limit: int | None) -> list[dict]:
        """Full rows of songs[offset:offset + limit] (limit None: to the end)."""
        part = self.songs[offset:None if limit is None else offset + limit]
        return [_track_view(session, c, r["t"], self.pre, self.shared) for r in part]


def library_list(session: Session, c: Config, q: str, playlist: int | None, status: str, sort: str,
                 dir: str) -> LibraryList:
    """The songs of the current filter (status: clean_status), in display order, and the counts of all filters: from
    the light view of every song of the library (or of the search), without building a row."""
    stmt = select(Track)
    if playlist:
        stmt = stmt.join(PlaylistEntry, PlaylistEntry.track_id == Track.id).where(PlaylistEntry.playlist_id == playlist)
        stmt = stmt.order_by(PlaylistEntry.position)
    else:
        stmt = stmt.order_by(Track.category, Track.series, Track.artist, Track.title)
    tracks = list(session.exec(stmt))
    if q.strip():  # not only exact spellings, best matches first (services/search.py)
        tracks = search.filter_tracks(session, q, tracks)
    pre, shared = rows_service.prefetch(session, tracks), _shared(session, c)
    songs = [_light_view(session, c, t, pre, shared, filename=sort == "file") for t in tracks]
    found = Counter(label for r in songs for label in r["labels"])
    counts = {key: sum(1 for r in songs if pred(r)) for key, (_name, pred) in QUICK_FILTERS.items()}
    counts |= {key: found[key] for key in FILTER_NAMES}
    counts |= {key: sum(found[k] for k in group) for key, (_name, group) in FILTER_GROUPS.items()}  # (never two on a song)
    if keys := set(filter_keys(status)):
        songs = [r for r in songs if r["labels"] & keys]
    else:
        songs = [r for r in songs if QUICK_FILTERS.get(status, QUICK_FILTERS[""])[1](r)]
    if status == "dup":  # the songs that belong together one below the other
        songs.sort(key=lambda r: min(r["t"].id, *(d.other for _t, d in r["duplicates"])))
    if sort in SORT_KEYS:  # click a column header: ascending, click again: descending
        songs.sort(key=lambda r: (SORT_KEYS[sort](r) == "", SORT_KEYS[sort](r)), reverse=dir == "desc")
        if dir == "desc":  # keep empty values at the bottom either way
            songs.sort(key=lambda r: SORT_KEYS[sort](r) == "")
    return LibraryList(songs, counts, pre, shared)


def _library_query(request: Request) -> str:
    """The page's query (tab, playlist, search, sort) without the paging and the error."""
    return urlencode([(k, v) for k, v in parse_qsl(request.url.query) if k not in ("error", "offset", "limit", "since")])


@app.get("/", response_class=HTMLResponse)
def library(request: Request, session: SessionDep, q: str = "", playlist: int | None = None, status: str = "",
            sort: str = "", dir: str = "asc", error: str = "", limit: int = 0):
    """limit: how many rows to build at once (the page drawn again after a change: as many as were shown)."""
    c = cfg()
    status = clean_status(status)
    since = rows_service.changes.seq()  # (before reading: a change made meanwhile is sent by the next poll)
    lst = library_list(session, c, q, playlist, status, sort, dir)
    limit = max(PAGE_ROWS, limit)
    rows = lst.rows(session, c, 0, limit)
    playlists = list(session.exec(select(Playlist).order_by(Playlist.name)))
    status_of_tools = tools.status(c)
    return render(request, "library.html", rows=rows, q=q, playlist=playlist, status=status, playlists=playlists,
                  quick=[(key, name) for key, (name, _pred) in QUICK_FILTERS.items()], counts=lst.counts,
                  filters=FILTERS, filter_icons=FILTER_ICONS, filter_tips=FILTER_TIPS,
                  groups=FILTER_GROUPS, chosen=filter_keys(status),
                  chosen_words=filter_words(filter_keys(status)), found=len(lst.songs), back=urlencode([(k, v) for k, v in parse_qsl(request.url.query) if k != "error"]),
                  labels=labels_found(session, c), sort=sort, dir=dir, error=error,
                  more=len(lst.songs) > len(rows),
                  next_offset=len(rows), query=_library_query(request), since=since, offset=0,
                  nothing_yet=not rows and session.exec(select(Track.id).limit(1)).first() is None,
                  tools=status_of_tools, coming=tools_coming(),
                  programs=setup.programs(status_of_tools), setup=setup.features(c, status_of_tools, youtube_account.account(c)),
                  ytdlp_failing=ytdlp_update.banner() and not connection.banner())


@app.get("/library-rows", response_class=HTMLResponse)
def library_more_rows(request: Request, session: SessionDep, q: str = "", playlist: int | None = None,
                      status: str = "", sort: str = "", dir: str = "asc", offset: int = 0, limit: int | None = None):
    """The next rows of the library page (scrolled to the end of the ones shown), with the row that asks for the
    ones after them. limit 0: all the rest ("Select all")."""
    c = cfg()
    status = clean_status(status)
    lst = library_list(session, c, q, playlist, status, sort, dir)
    rows = lst.rows(session, c, offset, PAGE_ROWS if limit is None else limit or None)
    playlists = list(session.exec(select(Playlist).order_by(Playlist.name)))
    return render(request, "_library_rows.html", rows=rows, playlists=playlists, more=len(lst.songs) > offset + len(rows),
                  next_offset=offset + len(rows), query=_library_query(request), offset=offset,
                  nothing_yet=not rows and session.exec(select(Track.id).limit(1)).first() is None)


_state_kept: dict[tuple, tuple[tuple[int, Config], float, dict]] = {}  # the poll's last answers: ((seq, settings), when, counts and ids)
STATE_KEPT_FOR = 30.0  # s; then worked out again even without a change (a file deleted outside the app)


@app.get("/library-state")
def library_state(session: SessionDep, q: str = "", playlist: int | None = None, status: str = "", sort: str = "",
                  dir: str = "asc", since: int = -1):
    """Polled by the library page: the tab counts and the songs of the current tab in order (songs move in and out
    of tabs while checks and downloads run), and the songs changed since `since` (their rows are drawn again; "all":
    a change that can't say which). Builds no row."""
    status = clean_status(status)
    c, now = cfg(), rows_service.changes.seq()
    changed = rows_service.changes.since(since) if since >= 0 else []
    key = (q, playlist, status, sort, dir)
    kept = _state_kept.get(key)
    if kept is None or kept[0] != (now, c) or time.monotonic() - kept[1] > STATE_KEPT_FOR:  # (nothing changed: as before)
        lst = library_list(session, c, q, playlist, status, sort, dir)
        if len(_state_kept) > 20:
            _state_kept.clear()
        kept = _state_kept[key] = ((now, c), time.monotonic(), {"counts": {**lst.counts, "filter": len(lst.songs)},
                                                                "ids": [r["t"].id for r in lst.songs]})
    return JSONResponse({**kept[2], "seq": now, "changed": changed})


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


def _names_from_video(session: Session, track: Track) -> None:
    """Automatic names back to what the video says (hints and locked fields stay). Nothing is looked up: that is what
    Search DB is for."""
    start_from_video(session, track, cfg())


def _forget_year(session: Session, track: Track) -> None:
    """The year only ever comes from a database entry (or from you): it leaves with the entry."""
    if track.year and not track.is_locked("year") and not track.is_hinted("year"):
        set_field(session, track, "year", "", origin="reset")
    automatic.found(track, "year", "")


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


def _songs(n: int) -> str:
    return f"{n} song{'' if n == 1 else 's'}"


def job_sync_files(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    """The files of songs whose names, cover or playlists changed: renamed and tagged again (bulk changes; the
    change itself is already saved)."""
    c = cfg()
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("files", tid, ctx):
            track = s.get(Track, tid)
            if track is None:
                continue
            ctx.progress(i - 1, len(track_ids), track.title)
            sync_track_file(s, track, c)
            s.commit()
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    return f"Audio files of {_songs(len(track_ids))} updated."


def sync_files_later(tracks: list) -> None:
    """Bulk changes: the files follow in the background (jobs panel), the page doesn't wait for them."""
    ids_ = [t if isinstance(t, int) else t.id for t in tracks]
    if ids_:
        jobs.submit_tracks("files", f"Update the files of {_songs(len(ids_))}", job_sync_files, ids_)
    else:
        request_export()


def job_bulk_wrong(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    """Bulk "Mark wrong DB Entry": the names go back to what the video says. A job: the files are
    written again, and a thumbnail LibSync doesn't have any more is loaded."""
    c, done, batch = cfg(), 0, history.new_batch()

    def change(s: Session, track: Track) -> bool:
        if not has_entry(track):
            return False
        with history.action(s, track, "db_wrong", batch=batch):
            reject_entry(s, track)
            s.add(track)
        sync_track_file(s, track, c)  # names, and a database cover that left
        return True

    for i, tid in enumerate(track_ids, start=1):
        with jobs.track_scope("entry", tid, ctx):
            done += bool(for_song(ctx, i - 1, len(track_ids), tid, change))
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    return f"DB entry marked as wrong: {_songs(done)}."


def reset_song(session: Session, track: Track) -> None:
    """"Reset Song": as if it had just been imported and never checked. The imported video, no sources found or
    added since, no database entry, no "wrong" marks, no hints, locks or approvals; names from the video, cover =
    the video's thumbnail (also instead of your own). The History stays, and Undo brings it all back."""
    track.locked_fields, track.hinted_fields, track.db_rejected, track.local_only = [], [], [], False
    videos.reset_sources(session, track)  # the imported video again; sources found or added since are forgotten
    session.flush()
    remove_entry(session, track)
    _names_from_video(session, track)
    _forget_year(session, track)
    redetect_cover(session, track, force=True)
    session.add(track)


def job_reset(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    """"Reset Song" for several songs."""
    c, batch = cfg(), history.new_batch()

    def reset(s: Session, track: Track) -> None:
        with history.action(s, track, "reset_song", batch=batch):
            reset_song(s, track)
        sync_track_file(s, track, c)

    for i, tid in enumerate(track_ids, start=1):
        with jobs.track_scope("reset", tid, ctx):
            for_song(ctx, i - 1, len(track_ids), tid, reset)
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    return (f"Reset {len(track_ids)} songs: no database entry, names and cover from the video. "
            "Search the databases to find their names again.")


def youtube_first(ctx: jobs.JobContext, kind: str, track_ids: list[int], key: str, plan, change, said, label: str = "") -> str:
    """A job that changes YouTube first and then LibSync, song by song (services/youtube_first.py: plan, change). said(n):
    what it says about n songs that are done. Returns its message."""
    run = YouTubeFirst(ctx, cfg())
    for i, tid in enumerate(track_ids):
        with jobs.track_scope(kind, tid, ctx):
            run.song(tid, key, plan, change, label=label, at=(i, len(track_ids)))
        if run.cancelled:
            break
    else:
        ctx.progress(len(track_ids), len(track_ids), "")
    return youtube_first_text(run, said(run.done))


def youtube_first_text(run: YouTubeFirst, said: str) -> str:
    """What such a job says at its end: what is done, and which songs stay as they were and why. Nothing done: it failed."""
    if not run.done and (run.failed or run.partly or run.cancelled):
        said = ""
        if not run.cancelled:  # (sign_in.ask did that)
            run.ctx.status = "failed"
    counts = [f"{n} {'video ' if n == 1 else 'videos '}{how}" for n, how in ((run.added, "added to"), (run.removed, "removed from")) if n]
    out = [said, f"{' and '.join(counts)} your YouTube playlists." if counts else "", left_alone(run.theirs).strip()]
    for why, titles in run.failed.items():
        out.append(f"Nothing changed for {_quoted(titles)}, in LibSync or on YouTube: {why.rstrip('.')}.")
    if run.partly:
        out.append("Only partly done, unchanged in LibSync: " + " | ".join(run.partly[:8]) + ".")
    return " ".join(x for x in out if x)


def _delete_steps(session: Session, track: Track) -> list[Step]:
    """Every video of the song leaves the YouTube playlists it is in."""
    return [Step(pid, video, False) for video, pids in untracked.on_youtube(session, track).items() for pid in pids]


def job_delete(ctx: jobs.JobContext, track_ids: list[int], keep_file: bool = True, keep_video: bool = True) -> str:
    """"Delete Song" for several songs, for one a job still works on (it waits for its turn), and with the videos: they
    leave your YouTube playlists first. A song YouTube refuses that for stays."""
    text = youtube_first(ctx, "delete", track_ids, "song_delete",
                         lambda s, t: [] if keep_video else _delete_steps(s, t),
                         lambda s, t, _note: _delete(s, [t], keep_file),
                         lambda n: f"Deleted {_songs(n)} from the library.")
    request_export()
    return text


def delete_songs(session: Session, tracks: list[Track], keep_file: bool = True, keep_video: bool = True) -> None:
    """"Delete Song": at once; in a job: a song a job still works on, and one whose video leaves YouTube too."""
    later = [t.id for t in tracks if jobs.pending_for(t.id) or (not keep_video and _delete_steps(session, t))]
    _delete(session, [t for t in tracks if t.id not in later], keep_file)
    if later:
        jobs.submit_tracks("delete", f"Delete {_songs(len(later))}", job_delete, later, keep_file, keep_video)
    request_export()


def _recycle(session: Session, files: list[str]) -> None:
    """Files (relative paths) that no song has any more go to the Recycle Bin. One that can't be deleted is an untracked
    file then, and the jobs panel says why."""
    root, failed = cfg().library_path.resolve(), []
    for name in files:
        path = (root / name).resolve()
        if root not in path.parents or not path.exists() or session.exec(
                select(AudioFile.id).where(func.lower(AudioFile.path) == name.lower())).first():
            continue  # gone already, or another song's file too
        try:
            recycle.recycle(path)
            remove_empty_dirs(path.parent, stop=root)
        except Exception as e:  # noqa: BLE001 - the others go on
            failed.append(f"{path.name}: {str(e)[:120]}")
    if failed:
        text = f"Not deleted ({len(failed)}): " + " | ".join(failed[:8])
        jobs.submit("notice", "Audio files that couldn't be deleted", lambda _ctx: text)


def _delete(session: Session, tracks: list[Track], keep_file: bool) -> None:
    """Out of the library; then, unless they are kept, the files into the Recycle Bin. What couldn't be deleted is an
    untracked song then."""
    files: list[str] = []
    for t in tracks if keep_file else ():  # the kept file says everything: imported again it is the same song
        f = audio_file_for(session, t.id)
        if file_exists(cfg(), f):
            untracked.refresh_tags(session, cfg(), f)
    for t in tracks:
        f = audio_file_for(session, t.id)
        if f is not None and not keep_file:
            files.append(f.path)
        delete_song(session, t)
    session.commit()
    _recycle(session, files)


def _playlist_steps(session: Session, track: Track, pl: Playlist, add: bool) -> list[Step]:
    """Added: the video in use. Removed: every video of the song, also an old one that is still there."""
    if pl.only_here:
        return []
    if add:
        src = preferred_source(session, track)
        return [Step(pl.id, src.external_id, True)] if src is not None and src.platform == "youtube" and src.alive else []
    return [Step(pl.id, v, False) for v in untracked.own_videos(session, track)]


def change_playlist(session: Session, tracks: list[Track], playlist_id: int, add: bool, youtube: bool) -> None:
    """Songs into a playlist or out of it: at once. youtube: in the YouTube playlist it comes from first, in a job."""
    pl = session.get(Playlist, playlist_id) or _404()
    if youtube and any(_playlist_steps(session, t, pl, add) for t in tracks):
        songs = f"“{tracks[0].title}”" if len(tracks) == 1 else _songs(len(tracks))
        jobs.submit_tracks("youtube", f"{'Add' if add else 'Remove'} {songs} {'to' if add else 'from'} “{pl.name}”, also on YouTube",
                           job_change_playlist, [t.id for t in tracks], playlist_id, add)
        return
    batch = history.new_batch()
    for t in tracks:
        _change_playlist(session, t, playlist_id, add, batch)
    session.commit()
    request_export()


def _change_playlist(session: Session, track: Track, playlist_id: int, add: bool, batch: str, note=lambda: None) -> None:
    with history.action(session, track, "playlist_add" if add else "playlist_remove", batch=batch):
        note()
        (add_to_playlist if add else remove_from_playlist)(session, playlist_id, track.id)


def job_change_playlist(ctx: jobs.JobContext, track_ids: list[int], playlist_id: int, add: bool) -> str:
    """Songs into a playlist or out of it, on YouTube first."""
    batch = history.new_batch()
    with _session() as s:
        pl = s.get(Playlist, playlist_id)
        name = pl.name if pl is not None else ""

    def plan(s: Session, track: Track) -> list[Step]:
        if (pl := s.get(Playlist, playlist_id)) is None:
            raise Refused("the playlist is gone")
        return _playlist_steps(s, track, pl, add)
    text = youtube_first(ctx, "youtube", track_ids, "playlist_add" if add else "playlist_remove", plan,
                         lambda s, t, note: _change_playlist(s, t, playlist_id, add, batch, note),
                         lambda n: f"{_songs(n)} {'added to' if add else 'removed from'} “{name}”.")
    request_export()
    return text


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
        # One string: as a list, a path with spaces is quoted as "/select,C:\\..." and Explorer opens Documents instead
        procs.popen(f'explorer /select,"{path}"')
    elif sys.platform == "darwin":
        procs.popen(["open", "-R", str(path)])
    else:
        procs.popen(["xdg-open", str(path.parent)])


# ---------------- actions on songs ----------------

@dataclass(frozen=True)
class SongAction:
    """What an action (its ACTIONS key) does to songs: the same from a row's state menu (/tracks/{id}/act/<key>), the
    song page (/tracks/{id}/do/<key>) and the selection bar (/tracks/bulk, action=<key>).
    when: the songs it acts on (it leaves the others alone). change(s, track, text): right away, one History entry
    per song, the file follows; returns what went wrong ("" if nothing). job(tracks, text): starts a job (returns
    what went wrong). many(ids): several songs in a job instead of `change` one by one (it goes online).
    one: only for one song at a time (text: a link you typed).
    view: what else must hold, by the song's row (track_view), for the Actions box to offer it (bulk_actions)."""
    when: Callable[[Track], bool] | None = None
    view: Callable[[dict], bool] | None = None
    change: Callable[[Session, Track, str], str] | None = None
    job: Callable[[list[Track], str], str] | None = None
    many: Callable[[list[int]], None] | None = None
    one: bool = False


def _of(tracks: list[Track]) -> str:
    """A job's label: the song's title, or how many songs."""
    return tracks[0].title if len(tracks) == 1 else _songs(len(tracks))


def _job(kind: str, label: str, fn, *args) -> Callable[[list[Track], str], str]:
    """A SongAction.job that starts fn for the songs (label: with {} for _of)."""
    def start(tracks: list[Track], _text: str) -> str:
        jobs.submit_tracks(kind, label.format(_of(tracks)), fn, [t.id for t in tracks], *args)
        return ""
    return start


def _search(tracks: list[Track], _text: str) -> str:
    """Search DB. One song: the databases are asked again, not answered from the kept answers."""
    jobs.submit_tracks("check", f"Check {_of(tracks)}", job_check_db, [t.id for t in tracks], False, "", "you",
                       len(tracks) == 1)
    return ""


def _do(fn: Callable[[Session, Track], Any]) -> Callable[[Session, Track, str], str]:
    """A SongAction.change from a change that has nothing to report."""
    def change(s: Session, t: Track, _text: str) -> str:
        fn(s, t)
        return ""
    return change


def _set(field: str, value: bool) -> Callable[[Session, Track, str], str]:
    return _do(lambda _s, t: setattr(t, field, value))


def _replace_on_youtube(s: Session, track: Track, _text: str) -> str:
    new = preferred_source(s, track) or _404()
    old_in = [pl for pl, _old in untracked.replaceable(s, track, new)]
    done, problems = untracked.replace_on_youtube(s, cfg(), track, new)
    return " | ".join(problems) or ("" if done else _not_swapped(old_in))


def _not_swapped(old_in: list[Playlist]) -> str:
    """Why Replace Video on YouTube had nothing to do. old_in: the playlists with an old video of the song."""
    return f"{_quoted([pl.name for pl in old_in])}: {youtube_access(cfg()).why_none(old_in)}" if old_in else NOT_IN_PLAYLIST


def swap_help(yt: YouTubeAccess, playlists: list[Playlist], this: str = "the song's video", track_id: int = 0) -> dict:
    """What Replace Video on YouTube says. playlists: those with an old video of the song. {"tip", "off": why it isn't
    possible, "left": the playlists it leaves alone (not_changed), "ask": the confirmation, only if there are some}."""
    mine, theirs = yt.split(playlists)
    off = yt.why_none(playlists) if playlists else "none of its YouTube playlists has an old video of the song"
    text = f"On YouTube, {this} takes the place of the old one in {_quoted([pl.name for pl in mine])}, and the old one is removed from {'it' if len(mine) == 1 else 'them'}."
    left = "" if off else not_changed(theirs)
    undo = "Undo in the History can take it back on YouTube too"
    return {"off": off, "left": left, "tip": f"{text} {left} {undo}".replace("  ", " "),
            "ask": confirm_attrs("Replace the video on YouTube?", text, f"{undo}.", "Replace Video", left=left,
                                 cost={"action": "video_youtube", "ids": [track_id]} if track_id else None) + Markup(" data-confirm-adds")
            if left else ""}


templates.env.globals.update(swap_help=swap_help, quoted=_quoted)


def job_replace_on_youtube(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    """"Replace Video on YouTube" for the selected songs (Actions box). Stops when the day's quota is used up, waits for
    the internet connection."""
    if len(track_ids) == 1:
        connection.require()
    batch, done, problems, theirs, access = history.new_batch(), 0, [], [], youtube_access(cfg())

    def replace(s: Session, track: Track) -> tuple[str, str | None, list[str]]:
        """(title, what went wrong, playlists of another channel); None: there are only such."""
        mine, others = access.split([pl for pl, _old in untracked.replaceable(s, track, preferred_source(s, track))])
        if others and not mine:
            return track.title, None, others
        with history.action(s, track, "video_youtube", batch=batch):
            return track.title, _replace_on_youtube(s, track, ""), others

    for i, tid in enumerate(track_ids):
        with jobs.track_scope("youtube", tid, ctx):
            result = for_song(ctx, i, len(track_ids), tid, replace)
            while result is not None and result[1]:
                if sign_in.ended(cfg()):
                    if not sign_in.ask(ctx, cfg(), len(track_ids) - i):
                        break
                    read_owners()  # it may be another channel
                    access = youtube_access(cfg())
                elif len(track_ids) == 1 or not _no_connection(result[1]) or not outages.connection_back(ctx, len(track_ids) - i):
                    break
                result = for_song(ctx, i, len(track_ids), tid, replace)
        if ctx.status == "cancelled":
            break
        if result is None:
            continue
        title, problem, others = result
        theirs += others
        if problem is None:
            continue
        done += not problem
        if problem:
            problems.append(f"{title}: {problem}")
        if youtube_account.LIMIT_USED_UP in problem:
            break
    else:
        ctx.progress(len(track_ids), len(track_ids), "")
    return (f"Replaced the videos of {done}/{len(track_ids)} songs on YouTube." + left_alone(theirs)
            + (" Not done: " + " | ".join(problems[:8]) if problems else ""))


def _no_connection(problem: str) -> bool:
    """YouTube couldn't be reached (youtube_account's words), because there is no internet connection."""
    return "can't be reached right now" in problem and connection.offline(sure=True)


COVER_NOT_LOADED = "Cover images did not respond. The cover stays as it was."


def _automatic_cover(s: Session, track: Track, _text: str) -> str:
    return {"failed": COVER_NOT_LOADED, "none": "No cover was found. It stays as it was."}.get(redetect_cover(s, track, force=True), "")


def mark_local_only(s: Session, track: Track) -> None:
    """"Mark as local only": the audio file is enough, no video is needed. Songs without a file are left alone."""
    if file_exists(cfg(), audio_file_for(s, track.id)):
        track.local_only = True


def _local_only_steps(session: Session, track: Track, on: bool) -> list[Step]:
    """(Un)marking a song as local only on YouTube: its videos leave the YouTube playlists they are in, or the video in
    use goes into those of the song's playlists that don't have it."""
    places = untracked.on_youtube(session, track)
    if on:
        if not file_exists(cfg(), audio_file_for(session, track.id)):
            return []  # (it can't be marked)
        return _delete_steps(session, track)
    src = preferred_source(session, track)
    if src is None or src.platform != "youtube" or not src.alive:
        return []
    missing, _left = untracked.mismatch(session, src, playlists_of(session, track.id), places)
    return [Step(pl.id, src.external_id, True) for pl in missing]


def job_local_only(ctx: jobs.JobContext, track_ids: list[int], on: bool) -> str:
    """Mark as local only / Remove local only mark, in your YouTube playlists first."""
    key, batch = "local_only" if on else "local_only_off", history.new_batch() if len(track_ids) > 1 else ""

    def change(s: Session, track: Track, note) -> None:
        with history.action(s, track, key, batch=batch):
            note()
            SONG_ACTIONS[key].change(s, track, "")
            s.add(track)
        after_track_change(s, track)
    return youtube_first(ctx, "youtube", track_ids, key,
                         lambda s, t: _local_only_steps(s, t, on) if SONG_ACTIONS[key].when(t) else None, change,
                         lambda n: f"{_songs(n)} {'marked as local only' if on else 'no longer marked as local only'}.")


def _restore_files(tracks: list[Track], _text: str) -> str:
    """"Restore … file": the Undo of what gave the songs a file of the other type (file_types.restorable)."""
    with _session() as s:
        entries = {tid: entry for tid, entry in file_types.restorable(s, cfg()).items() if tid in {t.id for t in tracks}}
    if entries:
        jobs.submit_tracks("download", f"{ACTION_NAMES['file_restore'].format(type=cfg().audio_format)}: {_of(tracks)}", job_undo,
                           list(entries), entries, history.new_batch() if len(entries) > 1 else "", False)
    return ""


def ask_file_type(key: str, r: dict | None = None) -> Markup:
    """What *Convert to …* and *Re-download as …* ask first. r: the song (track_view), None: the selected ones."""
    to, title = cfg().audio_format, f"{ACTION_NAMES[key].format(type=cfg().audio_format)}?"

    def texts(it: str, its: str, other: bool) -> tuple[str, str]:
        if key == "convert":
            return f"{it} may lose quality.", "Convert"
        return f"{its} downloaded as {to}." + (f" {it} may sound different." if other else ""), "Re-download"  # (not this video's sound)

    one = texts("The song", "The song's video is", r is None or r["src"] is None or r["file"].source_id != r["src"].id)
    text, ok = one if r is not None else texts("The songs", "The songs' videos are", True)
    return confirm_attrs(title, text, "", ok, one=None if r is not None else (title, one[0], "", ok)) + Markup(" data-confirm-adds")


SONG_ACTIONS: dict[str, SongAction] = {
    "db_search": SongAction(when=lambda t: not t.user_approved, job=_search),  # DB approved: no search
    "db_accept": SongAction(when=lambda t: t.db_status == "doubt" and bool(t.db_id),
                            job=_job("check", "Use the found DB entry of {}", job_check_db, True)),
    "db_own": SongAction(one=True, job=lambda ts, text: submit_own_entry(ts[0], text)),
    "db_approve": SongAction(when=can_approve_db, change=_do(lambda _s, t: approve(t))),
    "db_unapprove": SongAction(when=lambda t: t.user_approved, change=_do(lambda _s, t: unapprove(t))),
    "db_remove": SongAction(when=has_entry, change=_do(drop_entry)),  # song page only
    "db_wrong": SongAction(when=has_entry, change=_do(reject_entry),
                           many=lambda ids: jobs.submit_tracks("entry", f"Mark the DB entries of {_songs(len(ids))} as wrong",
                                                               job_bulk_wrong, ids)),
    "db_forget": SongAction(when=lambda t: bool(t.db_rejected), change=_do(forget_wrong_entries)),
    "data_auto": SongAction(when=data_not_automatic, change=_do(fill_data)),
    "data_approve": SongAction(when=lambda t: t.data_conflict, change=_set("data_approved", True)),
    "data_unapprove": SongAction(when=lambda t: t.data_approved, change=_set("data_approved", False)),
    "cover_auto": SongAction(view=lambda r: cover_not_automatic(r["t"], r["src"]),
                             change=_automatic_cover,
                             many=lambda ids: jobs.submit_tracks("covers", f"Covers of {_songs(len(ids))}", job_covers,
                                                                 ids)),
    "cover_keep_file": SongAction(when=lambda t: bool(t.cover_path) and t.cover_source == "file", change=_do(lambda _s, t: keep_cover(t))),
    "cover_keep_thumbnail": SongAction(when=is_thumbnail, change=_do(lambda _s, t: keep_cover(t))),
    "cover_none": SongAction(when=lambda t: bool(t.cover_path) or t.cover_source != "none", change=_do(remove_cover)),
    "video_check": SongAction(view=lambda r: r["src"] is not None, job=_job("videos", "Check the videos of {}", job_check_videos)),
    "video_find": SongAction(view=lambda r: (r["src"] is None or r["dead"] or r["age"]) and not r["suggested"],
                             job=_job("videos", "Find other sources of {}", job_find_sources)),
    "video_add": SongAction(one=True, change=lambda s, t, text: add_source_link(s, t, text)),
    "video_youtube": SongAction(view=lambda r: bool(r["swap_in"]), change=_replace_on_youtube,
                                many=lambda ids: jobs.submit_tracks("youtube", f"Replace the videos of {_songs(len(ids))} on YouTube",
                                                                    job_replace_on_youtube, ids)),
    "local_only": SongAction(when=lambda t: not t.local_only, view=lambda r: r["has_file"], change=_do(mark_local_only)),
    "local_only_off": SongAction(when=lambda t: t.local_only, change=_set("local_only", False)),
    "reset_song": SongAction(change=_do(reset_song),
                             many=lambda ids: jobs.submit_tracks("reset", f"Reset {_songs(len(ids))}", job_reset, ids)),
    "download": SongAction(view=lambda r: r["src"] is not None and not r["dead"] and not r["has_file"],
                           job=_job("download", "Download {}", job_download)),
    # Its file has another type than the library's
    "convert": SongAction(view=lambda r: r["convertible"], job=_job("convert", "Convert {}", job_convert)),
    "redownload": SongAction(view=lambda r: bool(r["other_type"]) and not r["no_download"],
                             job=_job("download", "Re-download {}", job_download, True)),
    "file_restore": SongAction(view=lambda r: bool(r["restore"]), job=_restore_files),
}


def _applies(act: SongAction, r: dict) -> bool:
    return (act.when is None or act.when(r["t"])) and (act.view is None or act.view(r))


def bulk_actions(r: dict) -> list[str]:
    """The conditional SONG_ACTIONS that apply to this song (its track_view): the Actions box shows how many of the
    selected songs each one is for, and leaves out those for none (data-acts of the row's tick box)."""
    return [key for key, act in SONG_ACTIONS.items() if (act.when or act.view) and _applies(act, r)]


templates.env.globals["bulk_actions"] = bulk_actions
templates.env.globals["ask_file_type"] = ask_file_type


def run_song_action(key: str, tracks: Track | list[Track], text: str = "", bulk: bool = False,
                    youtube: bool = False) -> str:
    """Run SONG_ACTIONS[key] for these songs (only those it acts on). Returns what went wrong, "" if nothing.
    bulk (the selection bar): `many` runs it, also for one song. Several songs: changes are one batch in the
    History, their files follow in the background. youtube: local_only / local_only_off on YouTube first, in a job."""
    act = SONG_ACTIONS.get(key) or _404()
    tracks = [t for t in (tracks if isinstance(tracks, list) else [tracks]) if act.when is None or act.when(t)]
    if not tracks or (act.one and len(tracks) > 1):
        return ""
    if act.job:
        return act.job(tracks, text)
    if act.many and (bulk or len(tracks) > 1):
        act.many([t.id for t in tracks])
        return ""
    if youtube and key in ("local_only", "local_only_off"):
        on = key == "local_only"
        with _session() as s:
            asked = any(_local_only_steps(s, t, on) for track in tracks if (t := s.get(Track, track.id)))
        if asked:
            jobs.submit_tracks("youtube", f"{ACTIONS[key][1]}: {_of(tracks)}, also on YouTube", job_local_only, [t.id for t in tracks], on)
            return ""
    if key == "video_youtube" and connection.offline(sure=True):
        return connection.MESSAGE
    batch = history.new_batch() if len(tracks) > 1 else ""
    problems = [song_change(t.id, key, lambda s, track: act.change(s, track, text), batch) for t in tracks]
    if len(tracks) == 1:
        with Session(get_engine()) as s:
            if (track := s.get(Track, tracks[0].id)) is not None:
                after_track_change(s, track)  # rename / tag the file, re-embed the cover
    else:
        sync_files_later(tracks)
    if COVER_NOT_LOADED in problems and connection.offline(sure=True):
        return connection.MESSAGE
    return " | ".join(p for p in problems if p)


@app.post("/tracks/{track_id}/reveal")
def reveal_file(track_id: int, session: SessionDep):
    """The File step of a row: show the song's file in the file explorer."""
    f = audio_file_for(session, track_id)
    if file_exists(cfg(), f):
        from music_organizer.services.library import absolute_path  # noqa: PLC0415
        reveal_in_explorer(absolute_path(cfg(), f))
    return Response(status_code=204)


@app.post("/tracks/{track_id}/act/{key}", response_class=HTMLResponse)
def row_action(request: Request, track_id: int, key: str, session: SessionDep, youtube: Annotated[bool, Form()] = False):
    """The state menus of a row post here (SONG_ACTIONS key; what you typed comes as HX-Prompt); returns the
    updated row, with what went wrong as an alert (library.html listens for app-alert)."""
    track = session.get(Track, track_id) or _404()
    session.close()  # (only read: a change has a session of its own)
    problem = run_song_action(key, track, unquote(request.headers.get("HX-Prompt", "")), youtube=youtube)
    response = render_row(request, session, session.get(Track, track_id) or _404())
    if problem:
        response.headers["HX-Trigger"] = json.dumps({"app-alert": problem})
    return response


def song_change(track_id: int, key: str, work, batch: str = "") -> Any:
    """A button's change of one song, as one History entry, in a replay unit (services/replay.py): what it asks
    online (a cover, the anime databases, YouTube) is asked without the write lock. work(s, track) runs again after
    each answer it needs; what it returns is the result. Committed."""
    def run(s: Session):
        track = s.get(Track, track_id)
        if track is None:
            return None
        with history.action(s, track, key, batch=batch):
            result = work(s, track)
            s.add(track)
        s.commit()
        return result
    return replay.unit(run)


@app.post("/tracks/{track_id}/playlist/{playlist_id}")
def toggle_playlist(track_id: int, playlist_id: int, session: SessionDep, member: Annotated[bool, Form()] = False,
                    youtube: Annotated[bool, Form()] = False):
    """Tick box in the row's playlist menu."""
    change_playlist(session, [session.get(Track, track_id) or _404()], playlist_id, member, youtube)
    return Response(status_code=204)


@app.post("/tracks/bulk-playlist")
def bulk_playlist(session: SessionDep, playlist_id: Annotated[int, Form()], ids: Annotated[list[int], Form()] = [],
                  member: Annotated[bool, Form()] = False, youtube: Annotated[bool, Form()] = False):
    """Tick box in the Actions playlist menu: add / remove all selected songs."""
    tracks = [t for t in (session.get(Track, i) for i in ids) if t]
    change_playlist(session, tracks, playlist_id, member, youtube)
    return Response(status_code=204)


@app.post("/tracks/{track_id}/forget-entry")
def detail_forget_entry(track_id: int, session: SessionDep, entry: Annotated[str, Form()]):
    """Song page: one wrong DB entry may be found again."""
    track = session.get(Track, track_id) or _404()
    with history.action(session, track, "db_forget"):
        forget_wrong_entries(session, track, entry)
    after_track_change(session, track)
    return _back(track_id)


@app.post("/tracks/{track_id}/do/{key}")
def detail_action(track_id: int, key: str, session: SessionDep, text: Annotated[str, Form()] = "",
                  youtube: Annotated[bool, Form()] = False):
    """The buttons of the song page (SONG_ACTIONS key; text: a link you typed; youtube: local only also on YouTube)."""
    track = session.get(Track, track_id) or _404()
    session.close()  # (only read: a change has a session of its own)
    return _back(track_id, run_song_action(key, track, text, youtube=youtube))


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
        with history.action(session, track, "reset_field" if mark == "reset" else "edit"):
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
    """mark: hint (💡) | lock (🔒) | reset (🗑: forget hint/lock, back to the automatic value)."""
    if mark == "reset":
        reset_field(session, track, field, cfg())
    else:
        set_field(session, track, field, value, origin="manual", lock=mark == "lock")


def job_reset_fields(ctx: jobs.JobContext, track_ids: list[int], field_names: list[str]) -> str:
    c, batch = cfg(), history.new_batch()

    def reset(s: Session, track: Track) -> None:
        with history.action(s, track, "reset_field", batch=batch):
            for f in field_names:
                reset_field(s, track, f, c)
        sync_track_file(s, track, c)

    for i, tid in enumerate(track_ids, start=1):
        with jobs.track_scope("reset", tid, ctx):
            for_song(ctx, i - 1, len(track_ids), tid, reset)
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    return f"Reset {', '.join(field_names)} of {_songs(len(track_ids))} to the automatic value."


@app.post("/tracks/bulk")
def bulk_edit(request: Request, session: SessionDep, action: Annotated[str, Form()], ids: Annotated[list[int], Form()] = [],
              playlist_id: Annotated[int | None, Form()] = None, back: Annotated[str, Form()] = "",
              value_title: Annotated[str, Form()] = "", value_artist: Annotated[str, Form()] = "",
              value_series: Annotated[str, Form()] = "", value_category: Annotated[str, Form()] = "",
              value_variant: Annotated[str, Form()] = "", value_year: Annotated[str, Form()] = "",
              value_theme: Annotated[str, Form()] = "", text: Annotated[str, Form()] = "",
              youtube: Annotated[bool, Form()] = False, keep_file: Annotated[bool, Form()] = True,
              keep_video: Annotated[bool, Form()] = True):
    """Every button in the selection bar posts here with its own `action`: a SONG_ACTIONS key (text: a link you
    typed) | song_delete | add-playlist | reset:<field> |
    set:<field> / setlock:<field> (value_<field>).
    Every button but Delete Song is sent in the background (header X-LibSync-Quiet): the answer is empty, the
    page stays (library.html, data-job)."""
    values = dict(title=value_title, artist=value_artist, series=value_series, category=value_category,
                  variant=value_variant, year=value_year, theme=value_theme)
    back_url = "/" + (f"?{back}" if back else "")
    quiet = bool(request.headers.get("x-libsync-quiet"))

    def done(error: str = "") -> Response:
        if error and quiet:  # shown in a message, the page stays
            return Response(error, status_code=422, media_type="text/plain")
        if error:
            return RedirectResponse(back_url + ("&" if "?" in back_url else "?") + "error=" + quote(error),
                                    status_code=303)
        return Response(status_code=204) if quiet else RedirectResponse(back_url, status_code=303)
    tracks = [t for t in (session.get(Track, i) for i in ids) if t]
    if not tracks:
        return done()
    if action in SONG_ACTIONS:
        if SONG_ACTIONS[action].view:  # the songs the button counted, no others
            tracks = [r["t"] for r in track_views(session, cfg(), tracks) if _applies(SONG_ACTIONS[action], r)]
        session.close()  # (only read: each change has a session of its own)
        return done(run_song_action(action, tracks, text, bulk=True, youtube=youtube))
    if action == "song_delete":
        if len(tracks) > 1:  # files tagged or recycled one by one: in the jobs panel
            jobs.submit_tracks("delete", f"Delete {_songs(len(tracks))}", job_delete, [t.id for t in tracks],
                               keep_file, keep_video)
        else:
            delete_songs(session, tracks, keep_file, keep_video)
        return done()
    batch = history.new_batch()
    kind, _, arg = action.partition(":")
    if action == "add-playlist" and playlist_id:
        for t in tracks:
            with history.action(session, t, "playlist_add", batch=batch):
                add_to_playlist(session, playlist_id, t.id)
    elif kind == "reset" and arg in EDITABLE_FIELDS:  # 🗑 on one bulk line
        jobs.submit_tracks("reset", f"Reset {arg} of {len(tracks)} songs", job_reset_fields,
                           [t.id for t in tracks], [arg])
        return done()
    elif kind in ("set", "setlock"):
        if arg not in EDITABLE_FIELDS:
            return done()
        try:
            for t in tracks:
                with history.action(session, t, "edit", batch=batch):
                    set_field(session, t, arg, values[arg], origin="manual", lock=kind == "setlock")
        except EditError as e:
            session.rollback()
            return done(str(e))
    session.commit()
    sync_files_later(tracks)  # renamed / tagged in the background
    return done()


# ---------------- track detail ----------------

@app.post("/tracks/{track_id}/delete")
def track_delete(track_id: int, session: SessionDep, back: Annotated[str, Form()] = "",
                 keep_file: Annotated[bool, Form()] = True, keep_video: Annotated[bool, Form()] = True):
    """Delete Song on the song page: back to the library as you left it (its query)."""
    delete_songs(session, [session.get(Track, track_id) or _404()], keep_file, keep_video)
    return RedirectResponse("/" + (f"?{back}" if back else ""), status_code=303)


@app.get("/tracks/{track_id}", response_class=HTMLResponse)
def track_detail(request: Request, track_id: int, session: SessionDep, error: str = "", note: str = ""):
    track = session.get(Track, track_id) or _404()
    sources = list(session.exec(select(Source).where(Source.track_id == track_id).order_by(Source.id)))
    member_ids = {e.playlist_id for e in session.exec(select(PlaylistEntry).where(PlaylistEntry.track_id == track_id))}
    playlists = list(session.exec(select(Playlist).order_by(Playlist.name)))
    aka = {"Artist": [alias_service.names(session, "artist", a)[1:] for a in split_artists(track.artist)],
           "Title": [alias_service.names(session, alias_service.title_kind(track), track.title)[1:]],
           "Series": [alias_service.names(session, "series", track.series)[1:]] if track.series else []}
    aka = {k: sorted({n for group in v for n in group}) for k, v in aka.items()}
    r, yt = track_view(session, cfg(), track), youtube_access(cfg())
    r["search_url"] = r["search_url"] or search_url((videos.search_queries(session, track) or [track.title])[0])
    return render(request, "track.html", r=r, sources=sources, aka=aka, not_duplicates=duplicates.said_different(session, track_id),
                  this_info=dup_details(session, r) if r["duplicates"] else None,
                  others=[(o, d, merge_view(session, r, o, f"Duplicate {n}", yt))
                          for n, (other, d) in enumerate(r["duplicates"], start=1) for o in [track_view(session, cfg(), other)]],
                  suggestions=videos.suggestions(session, track), wrong_sources=videos.wrong_sources(session, track),
                  changes=history.page(session, track, bool(jobs.pending_for(track_id))), playlists=playlists,
                  member_ids=member_ids, error=error, note=note, ask_undo=ask_undo, ask_undo_all=ask_undo_all)


@app.post("/tracks/{track_id}/fields")
def save_fields(request: Request, track_id: int, session: SessionDep,
                title: Annotated[str, Form()], artist: Annotated[str, Form()] = "",
                series: Annotated[str, Form()] = "", category: Annotated[str, Form()] = "",
                variant: Annotated[str, Form()] = "original", year: Annotated[str, Form()] = "",
                lock: Annotated[bool, Form()] = False):
    track = session.get(Track, track_id) or _404()
    try:
        with history.action(session, track, "edit"):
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


@app.post("/tracks/{track_id}/reviewed")
def mark_reviewed(track_id: int, session: SessionDep, value: Annotated[bool, Form()] = True):
    track = session.get(Track, track_id) or _404()
    with history.action(session, track, "db_approve" if value else "db_unapprove"):
        if not value:
            unapprove(track)
        elif can_approve_db(track):
            approve(track)
        session.add(track)
        session.add(track)
    after_track_change(session, track)
    return _back(track_id)


@app.post("/tracks/{track_id}/data-approval")
def data_approval(track_id: int, session: SessionDep, value: Annotated[bool, Form()] = True):
    track = session.get(Track, track_id) or _404()
    with history.action(session, track, "data_approve" if value else "data_unapprove"):
        track.data_approved = value
        session.add(track)
    session.commit()
    return _back(track_id)


UNDO_SEARCH_NOTE = ("The next search may find the same entry again. To keep it from coming back, use "
                    f"{ACTIONS['db_wrong'][1]}, or lock the names you want to keep.")


def ask_undo(e: dict, yt: YouTubeAccess) -> Markup:
    """The Undo of a History entry with YouTube steps asks first: also on YouTube? (unticked, like the other YouTube
    tick boxes: a video may be gone)."""
    if not e["youtube"]:
        return Markup("")
    loads = " The song needs to be downloaded again." if "file" in e["loads"] else ""
    of = [step.new_data["playlist_id"] for step in e["youtube"]]
    with _session() as s:
        lists = {p.id: p for p in s.exec(select(Playlist).where(Playlist.id.in_(of)))}
    mine = yt.split(list(lists.values()))[0]
    n = sum(pid in {p.id for p in mine} for pid in of) if mine else len(of)
    option = confirm_option("youtube", f"Also undo on YouTube ({n} change{'' if n == 1 else 's'} to your playlists)",
                            why_not=yt.why_none(list(lists.values())), left=yt.left_out(list(lists.values())))
    return confirm_attrs(f"{ACTIONS['history_undo'][1]}: {e['label']}?",
                         "The song goes back to how it was before; if you also undo it on YouTube and YouTube refuses, nothing changes." + loads,
                         "", ACTIONS["history_undo"][1], [option], cost={"action": "undo", "ids": [e["a"].id]})


def ask_undo_all(e: dict) -> Markup:
    """"Undo for all" asks first when it downloads."""
    if "file" not in e["loads"]:
        return Markup("")
    return confirm_attrs(f"{ACTIONS['history_undo_all'][1]} {e['batch']}: {e['label']}?",
                         "The songs need to be downloaded again.", "", ACTIONS["history_undo"][1])


def _youtube_changes(session: Session, action: str, ids: list[int], pl: Playlist | None) -> list[dict[int, int]]:
    """What the action would change on YouTube, for each of its songs: {playlist: videos added or removed}. ids: the
    songs; undo: the History entries; untracked_delete: the rows; dup_merge: the song that stays and the other one."""
    there = youtube_units.places(session)
    if action == "undo":
        return [youtube_units.changes(undo_steps(session, act), there) for i in ids if (act := session.get(Action, i))]
    if action == "untracked_delete":
        return [dict.fromkeys((p.id for p in item.playlists), 1) for item in untracked.listed(session, cfg(), names=False)
                if item.row.kind == "video" and item.row.id in set(ids)]
    tracks = [t for i in ids if (t := session.get(Track, i))]
    if action == "dup_merge":
        if len(tracks) != 2:
            return []
        plan, _foreign = merge_youtube(session, *tracks, youtube_access(cfg()))
        return [{pid: bool(step["insert"]) + len(step["remove"]) for pid, step in plan.items()}]
    if action == "video_youtube":
        return [_swap_changes(session, t) for t in tracks]
    if action in ("playlist_add", "playlist_remove"):
        steps = (lambda t: _playlist_steps(session, t, pl, action == "playlist_add")) if pl is not None else (lambda _t: [])
    elif action == "song_delete":
        steps = lambda t: _delete_steps(session, t)  # noqa: E731
    elif action in ("local_only", "local_only_off"):
        steps = lambda t: _local_only_steps(session, t, action == "local_only") if SONG_ACTIONS[action].when(t) else []  # noqa: E731
    else:
        _404()
    return [youtube_units.changes(steps(t), there) for t in tracks]


def _swap_changes(session: Session, track: Track) -> dict[int, int]:
    """Replace Video on YouTube: the new video in, the old ones out."""
    src = preferred_source(session, track)
    if src is None or src.platform != "youtube" or not src.alive:
        return {}
    has = untracked.on_youtube(session, track).get(src.external_id, [])
    return {pl.id: (pl.id not in has) + len(old) for pl, old in untracked.replaceable(session, track, src)}


@app.post("/youtube-cost")
def youtube_cost(session: SessionDep, action: Annotated[str, Form()], ids: Annotated[str, Form()] = "",
                 playlist_id: Annotated[int, Form()] = 0):
    """Asked by the confirmation window of an action that changes YouTube (templates/base.html): what it needs of today's
    units. {"text": "" if there is nothing to say, "short": they aren't enough}. ids: "3,5,8"."""
    access = youtube_access(cfg())
    if access.why:
        return {"text": "", "short": False}
    songs = _youtube_changes(session, action, [int(i) for i in ids.split(",") if i.isdecimal()], session.get(Playlist, playlist_id))
    mine = {pl.id: pl for pl in access.split(list(session.exec(select(Playlist))))[0] if not pl.only_here}
    need = youtube_units.estimate(songs, mine, read_each=action == "video_youtube")
    return {"text": cost_text(need, "video" if action == "untracked_delete" else "song"), "short": need.units > need.left}


def cost_text(need: youtube_units.Estimate, thing: str = "song") -> str:
    """The line of the confirmation about the YouTube Data API's daily limit; for a single song only if the limit isn't enough."""
    units, left = f"{-(-need.units // 10) * 10:,}", f"{need.left // 10 * 10:,}"
    if need.units <= need.left:
        return f"Needs about {units} of the {left} units that are left of the YouTube Data API's daily limit." if need.songs > 1 else ""
    text = f"The YouTube Data API's limit isn't enough: this needs about {units} units, and {left} are left until {day_time(http.resets_at('youtube_api'))}."
    if need.songs == 1 or not need.enough:
        return text
    return f"{text} That is enough for about {need.enough} of {need.songs} {thing}s."


def undo_now(session: Session, act: Action, batch: str = "", loaded: history.Loaded | None = None,
             in_job: bool = False, note: Callable[[int], None] = lambda _entry: None) -> Action:
    """Undo of one History entry in LibSync, saved: all of it, or nothing (history.UndoError says why). note: gets the new entry."""
    try:
        with safe_files.all_or_nothing():
            new = history.undo(session, act, batch, in_job, loaded)
            note(new.id)
            sync_track_file(session, session.get(Track, act.track_id), cfg())
            session.commit()
    except history.UndoError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        logging.getLogger("libsync").warning("Undo of entry %s", act.id, exc_info=True)
        raise history.UndoError(IN_USE if isinstance(e, PermissionError) else f"It didn't work: {str(e)[:200]}") from e
    request_normalize()  # (a file that comes back may be from before the setting)
    request_export()
    return new


def undo_entry(session: Session, act: Action, batch: str = "") -> str:
    """Undo of one History entry in LibSync (raises history.UndoError). Returns the note for the page ('' or how to keep an
    undone search from coming back)."""
    new = undo_now(session, act, batch)
    base = history.base_of(session, act)
    notes = [UNDO_SEARCH_NOTE if base.key in history.SEARCHES and new.key == "undo" else "",
             COVER_LEFT if history.cover_left(session, act, new) else ""]
    return " ".join(filter(None, notes))


COVER_LEFT = "The cover from before is no longer kept: the cover stays as it is."


@app.post("/tracks/{track_id}/history/{action_id}/undo")
def undo(track_id: int, action_id: int, session: SessionDep, youtube: Annotated[bool, Form()] = False,
         every: Annotated[bool, Form()] = False):
    """Undo (or redo) of a History entry; every: of the whole bulk action it belongs to, for all its songs. youtube: the
    entries with YouTube steps in a job, on YouTube first. What has to be loaded first (history.to_load): in a job too."""
    act = session.get(Action, action_id)
    if act is None or act.track_id != track_id:
        _404()
    todo = [act]
    if every and act.batch:
        todo = list(session.exec(select(Action).where(Action.batch == act.batch, Action.undone_by == None)))  # noqa: E711
    batch, note, refused = history.new_batch() if len(todo) > 1 else "", "", []
    later: dict[int, int] = {}  # song -> its entry, for the job
    on_youtube = False
    for a in todo:
        try:
            steps = youtube and bool(history.youtube_steps(session, a))
            if steps or history.to_load(session, a):
                if problem := history.undo_problem(session, a, busy=bool(jobs.pending_for(a.track_id))):
                    raise history.UndoError(problem)
                later[a.track_id] = a.id
                on_youtube |= steps
                continue
            note = undo_entry(session, a, batch) or note
        except history.UndoError as e:
            session.rollback()
            if len(todo) == 1:
                return _back(track_id, str(e))
            t = session.get(Track, a.track_id)
            refused.append(f"{t.title if t else a.track_id}: {e}")
    if later:
        label = f"Undo on YouTube: {history.label_of(act)}" if on_youtube else history.undo_label(session, act)
        jobs.submit_tracks("youtube" if on_youtube else "download", label, job_undo, list(later), later, batch, on_youtube)
    if refused:
        return _back(track_id, f"Not undone for {len(refused)} of {len(todo)} songs: " + " | ".join(refused[:5]))
    return _back(track_id, note=note)


def undo_steps(session: Session, act: Action) -> list[Step]:
    """The YouTube steps of a History entry reversed, newest first."""
    return [Step(x["playlist_id"], x["video_id"], x["op"] == "remove", x.get("position") if x["op"] == "remove" else None)
            for x in history.youtube_steps(session, act)]


def load_for_undo(s: Session, act: Action, track: Track) -> tuple[history.Loaded, Fetched | None]:
    """What the Undo needs and LibSync doesn't keep: the audio file and the cover (None: not to be had any more). Raises DownloadError.
    The second one: to drop at the end."""
    need, loaded, fetched = history.to_load(s, act), history.Loaded(), None
    if "file" in need:
        fetched = fetch_again(s, track, cfg(), history.file_source(s, act, need["file"]), need["file"]["format"])
        try:
            loaded.file = convert(fetched)
        except BaseException:
            fetched.drop()
            raise
    if "cover" in need:
        log = http.AskLog()
        with http.asking(log):
            loaded.cover = load_origin(need["cover"]["origin"])
        if loaded.cover is None and any(a.error for a in log.asked.values()):  # it may be there later: not undone without it
            if fetched is not None:
                fetched.drop()
            raise DownloadError("The cover from before can't be loaded now. Try again later")
    return loaded, fetched


def job_undo(ctx: jobs.JobContext, track_ids: list[int], entries: dict[int, int], batch: str, on_youtube: bool = True) -> str:
    """Undo of History entries ({song: entry}), on YouTube first: each YouTube step reversed, newest first (a video LibSync
    added is taken out, one it took out goes back to its place). Noted as steps of the undo, so a redo can do them again.
    Before all that, what LibSync doesn't keep is loaded (load_for_undo): without the audio file nothing is undone."""
    kind, loaded = "youtube" if on_youtube else "download", history.Loaded()
    failed: dict[int, tuple[str, str]] = {}  # song -> its title, why
    covers_left: list[str] = []
    with _session() as s:
        act = s.get(Action, next(iter(entries.values())))
        label = history.label_of(history.base_of(s, act)) if act is not None else ""

    def entry(s: Session, track: Track) -> Action | None:
        return s.get(Action, entries[track.id])

    def plan(s: Session, track: Track) -> list[Step] | None:
        act = entry(s, track)
        if act is None:
            return None
        if problem := history.undo_problem(s, act):
            raise Refused(problem)
        return undo_steps(s, act) if on_youtube else []

    def change(s: Session, track: Track, note) -> None:
        act = entry(s, track)
        new = undo_now(s, act, batch, loaded, in_job=True, note=note)
        if history.cover_left(s, act, new):
            covers_left.append(track.title)

    def load(tid: int) -> Fetched | None:
        nonlocal loaded
        loaded = history.Loaded()
        with _session() as s:
            track = s.get(Track, tid)
            act = entry(s, track) if track is not None else None
            if act is None or history.undo_problem(s, act):  # (run.song says it)
                return None
            title, f = track.title, audio_file_for(s, tid)
            if f is not None and safe_files.in_use(cfg().library_path / f.path):  # (before the download, and before YouTube)
                failed[tid] = title, IN_USE
                return None
            try:
                loaded, fetched = load_for_undo(s, act, track)
            except DownloadError as e:
                failed[tid] = title, str(e)
                return None
            return fetched

    with _session() as s:
        loads = any(history.to_load(s, act) for i in entries.values() if (act := s.get(Action, i)) is not None)
    run = YouTubeFirst(ctx, cfg())
    songs = outages.songs(ctx, track_ids, outages.UNDO, ["youtube"], again=lambda tid: tid in failed) if loads else enumerate(track_ids)
    for done, tid in songs:
        failed.pop(tid, None)
        with jobs.track_scope(kind, tid, ctx):
            ctx.progress(done, len(track_ids), "")
            fetched = load(tid)
            try:
                if tid not in failed:
                    run.song(tid, "undo", plan, change, label=f"Undo: {label}", at=(done, len(track_ids)))
            finally:
                if fetched is not None:
                    fetched.drop()
        if run.cancelled:
            break
    else:
        ctx.progress(len(track_ids), len(track_ids), "")
    for title, why in failed.values():
        run.failed.setdefault(why, []).append(title)
    text = youtube_first_text(run, f"Undone for {_songs(run.done)}.")
    if covers_left:
        text += f" The cover from before is no longer kept, the cover stays as it is: {_quoted(covers_left)}."
    request_export()
    return text


@app.post("/tracks/{track_id}/download")
def download(track_id: int, session: SessionDep):
    track = session.get(Track, track_id) or _404()
    jobs.submit_tracks("download", f"Download {track.title}", job_download, [track_id],
                       file_exists(cfg(), audio_file_for(session, track_id)))
    return _back(track_id)


NOT_IN_PLAYLIST = "The song's old video is in none of its YouTube playlists."


def replace_song(session: Session, track: Track, src: Source, youtube: bool, overwrite: bool = False) -> tuple[bool, str]:
    """"Replace source link locally": the source becomes the song's video in LibSync. "Replace Video on YouTube": first in
    the YouTube playlists; if none of them has it then, nothing is changed here either. overwrite: the song's file too.
    (done?, what went wrong)"""
    problems: list[str] = []
    if youtube:
        old_in = [pl for pl, _old in untracked.replaceable(session, track, src)]
        done, problems = untracked.replace_on_youtube(session, cfg(), track, src)
        if not done:
            return False, " | ".join(problems) or _not_swapped(old_in)
    _use_source(session, track, src, overwrite)
    return True, " | ".join(problems)


def add_source_link(session: Session, track: Track, url: str) -> str:
    """"Add source link": read the link, make it the song's video. Returns an error message, "" if done."""
    src, error = read_source_link(session, track, url)
    if src is not None:
        _use_source(session, track, src)
    return error


def read_source_link(session: Session, track: Track, url: str) -> tuple[Source | None, str]:
    """The source a link leads to, known as one of the song's (not used yet), or (None, what is wrong with it)."""
    url = url.strip()
    if not url:
        return None, "Paste the link of a YouTube video (or SoundCloud, Bandcamp)."
    try:
        info, state, reason = read_video(url, cfg())
    except Exception as e:  # noqa: BLE001 - not a video link, no connection
        return None, f"Couldn't read that link: {str(e)[:200]}"
    if info is None:
        return None, (f"That video can't be used: {reason}" if state
                      else "YouTube gave no answer about that video: try again later.")
    platform = (info.get("extractor_key") or "web").lower()
    ext_id = str(info.get("id"))
    existing = session.exec(select(Source).where(Source.platform == platform, Source.external_id == ext_id)).first()
    if existing and existing.track_id != track.id:
        return None, f"That source already belongs to another song (#{existing.track_id})"
    src = existing or Source(track_id=track.id, platform=platform, external_id=ext_id,
                             url=info.get("webpage_url") or url, origin="link")
    snapshot_source(src, info)
    set_video_state(src, state, reason)
    session.add(src)
    session.flush()
    return src, ""


def _use_source(session: Session, track: Track, src: Source, overwrite: bool = False) -> None:
    """Another source becomes the song's video (you chose it). Then, as for a newly imported song: the databases
    are searched and the automatic cover follows (job_after_pick). overwrite: the song's file is made from it, also if
    it already was the song's video. The file is renamed here before the job starts: never both at the same time."""
    changed = videos.use_source(session, track, src)
    if changed and not src.replacement:
        might_be_found_now(session, track)  # another video: other names to search with
    rec = history.current(track.id)
    join = {track.id: rec.action_id()} if rec is not None else {}
    if changed or overwrite:  # part of the same History entry: once that is saved
        title = track.title
        history.after_commit(session, lambda: jobs.submit_tracks(
            "check", f"Look up {title} with its new video", job_after_pick, [track.id], overwrite, join, changed))
    after_track_change(session, track)


def refresh_after_pick(s: Session, track: Track, c: Config, overwrite: bool = False) -> str:
    """What a new song gets on import, for a song that got another video: a database search (the names start from
    the song's own video, so a replacement leaves them as they were) and the automatic cover (the entry's, else
    the new video's thumbnail; a cover you chose stays). overwrite: the video's audio replaces the song's file, which
    goes to the Recycle Bin once the new one is there. Returns what went wrong with the file."""
    lookup_after_pick(s, track, c)
    s.commit()
    sync_track_file(s, track, c)
    s.commit()
    return file_after_pick(s, track, c, overwrite)


def lookup_after_pick(s: Session, track: Track, c: Config, changed: bool = True, offline: bool = False) -> None:
    """refresh_after_pick's names and cover (online: in a replay unit in a job). changed: it is another video than before: a
    thumbnail never outlives its video. offline: no internet connection: the search is left for later (Search DB)."""
    if c.music_db_lookup and not track.user_approved:
        if not offline:
            run_check(s, track, c)
        elif not has_entry(track) or not getattr(preferred_source(s, track), "replacement", False):  # (it keeps the names)
            track.db_dirty = track.db_stale = True
            s.add(track)
    if track.cover_source not in (*OWN_COVERS, "database") and redetect_cover(s, track) == "none" and changed and is_thumbnail(track):
        track.cover_path, track.cover_source, track.updated_at = None, "", utcnow()
        s.add(track)


def file_after_pick(s: Session, track: Track, c: Config, overwrite: bool = False) -> str:
    """refresh_after_pick's file. Returns what went wrong with it."""
    # its audio is already here from the source window: the song's file is made from it (no second download)
    if overwrite or (not file_exists(c, audio_file_for(s, track.id)) and usable_preview(preferred_source(s, track), c)):
        title = track.title
        try:
            download_track(s, track, c, force=overwrite, to_bin=True)
            request_export()
            request_normalize()
            check_duplicates()
        except Exception as e:  # noqa: BLE001 - the file it had is still there
            s.rollback()
            logging.getLogger("libsync").warning("Song %s: no new file", title, exc_info=True)
            return f"{title}: {str(e)[:200]}" if overwrite else ""
    return ""


def job_after_pick(ctx: jobs.JobContext, track_ids: list[int], overwrite: bool = False,
                   join: dict[int, int] | None = None, changed: bool = True) -> str:
    """join: {song: the History entry of the change of video}: the lookup is part of it (else an entry of its own).
    changed: False: only the file is made again (overwrite), the video is the same."""
    c, failed, filed = cfg(), [], set()
    open_: dict[int, tuple[int | None, bool]] = {}  # Incomplete songs (_follow)
    offline = len(track_ids) == 1 and connection.offline(sure=True)  # (several: outages.songs waits)
    # (offline too: its video was changed already, and the new file may be here from the source window)
    for done, tid in _searched_songs(ctx, track_ids, c, refuse=False):
        origin = "you" if join else "auto"

        def lookup(s: Session, track: Track) -> tuple[int, dict]:
            with history.action(s, track, "lookup", join=(join or {}).get(tid), origin=origin) as rec:
                lookup_after_pick(s, track, c, changed, offline)
            sync_track_file(s, track, c)
            return rec.row.id if rec.row is not None else (join or {}).get(tid) or 0, dict(track.incomplete or {})

        with jobs.track_scope("check", tid, ctx):
            looked_up = for_song(ctx, done, len(track_ids), tid, lookup)  # online: no write lock meanwhile
            if looked_up is None:
                continue
            entry, incomplete = looked_up
            open_.pop(tid, None)
            if incomplete:
                open_[tid] = entry or None, search_log.lacks_song_search(incomplete)
            if tid in filed:  # (searched again: it has its file)
                continue
            filed.add(tid)
            with _session() as s:  # the file (a download): the same History entry
                track = s.get(Track, tid)
                if track is None:
                    continue
                with history.action(s, track, "lookup", join=entry or None, origin=origin):
                    failed += filter(None, [file_after_pick(s, track, c, overwrite)])
                s.commit()
    later = _follow(ctx, open_, len(track_ids))
    ctx.progress(len(track_ids), len(track_ids), "")
    request_export()
    if failed:
        return "The audio file wasn't overwritten, the old one is still there. " + " | ".join(failed[:5])
    if offline:
        return "No internet connection: the song has its new video, but the databases weren't searched. Search DB does it later."
    return f"Looked up {len(track_ids)} songs with their new video: database search and cover{' and audio file' if overwrite else ''}." + _follow_note(later)


@app.post("/tracks/{track_id}/sources")
def add_source(track_id: int, session: SessionDep, url: Annotated[str, Form()]):
    track = session.get(Track, track_id) or _404()
    with history.action(session, track, "video_add"):
        error = add_source_link(session, track, url)
    session.commit()
    return _back(track_id, error)


# ---------------- the source window ("Find another source") ----------------
# One source at a time with a preview: Replace Video on YouTube / locally, Show next and Previous source (only looking).
# On the last one Find more sources: YouTube is searched for ones the song doesn't have yet; the ones you saw stay.
# Mark wrong source is the only thing here that marks a source as not this song.

def sources_after(session: Session, track: Track, src: Source) -> list[Source]:
    """The sources the window shows after this one."""
    found = videos.alternatives(session, track)
    return found[next((i for i, s in enumerate(found) if s.id == src.id), -1) + 1:]


def picker_view(request: Request, session: Session, track: Track, error: str = "",
                show: Source | None = None, after: Source | None = None) -> HTMLResponse:
    """show: this source. after: the one that follows this one (Find more sources); none yet: the search, or a link of yours."""
    last = None  # the source you saw last, while nothing follows it
    if after is not None and after.track_id == track.id:
        following = sources_after(session, track, after)
        show, last = (following[0], None) if following else (None, after)
    found = others = videos.alternatives(session, track)
    if (show is not None and show.track_id == track.id and not show.rejected and show.id != track.preferred_source_id
            and all(s.id != show.id for s in found)):
        found = [show, *found]  # one that is gone ("Show source"): going back to it is possible
    at = next((i for i, s in enumerate(found) if show is not None and s.id == show.id), 0)
    best = found[at] if found and last is None else None
    searching = "videos" in jobs.pending_for(track.id)
    own = names_source(session, track)
    c = cfg()
    if others and not searching and (videos.comparable(session, track, c) and any(map(videos.uncompared, others))
                                     or videos.thumbnails_wanted(others)):
        _compare_sources([track.id])  # sources it already had, a link of yours
    swap_in = [p for p, _old in untracked.replaceable(session, track)]
    swap = swap_help(youtube_access(c), swap_in, "this video")
    no_swap = ("this source is gone" if best is not None and not best.alive else NOT_IN_PLAYLIST if not swap_in
               else swap["off"])
    return render(request, "_picker.html", t=track, has_file=file_exists(c, audio_file_for(session, track.id)), swap=swap, no_swap=no_swap,
                  best=best, more=len(found) - at - 1, after=found[at + 1] if at + 1 < len(found) else None,
                  before=last or (found[at - 1] if at else None), last=last,
                  comparing=best is not None and best.alive and comparing(session, track, best),
                  searching=searching and best is None, own=own, current=preferred_source(session, track),
                  length=videos.reference_length(session, track, c), note=_found_note.get(track.id, ""),
                  error=error, search_url=search_url((videos.search_queries(session, track) or [track.title])[0]))


def comparing(session: Session, track: Track, src: Source) -> bool:
    """Is the sound of this source being compared with the song's file (the window then asks again)?"""
    return (videos.uncompared(src) and bool({"videos", "sound"} & jobs.pending_for(track.id))
            and videos.comparable(session, track, cfg()))


@app.get("/tracks/{track_id}/picker/{source_id}/sound", response_class=HTMLResponse)
def picker_sound(request: Request, track_id: int, source_id: int, session: SessionDep):
    """Asked every second while the source shown is compared: only this line changes, the preview plays on."""
    track, src = session.get(Track, track_id), session.get(Source, source_id)
    if track is None or src is None or src.track_id != track_id:
        return HTMLResponse("")
    return render(request, "_picker_sound.html", t=track, best=src, comparing=comparing(session, track, src))


def _search_sources(track: Track, more: bool = False) -> None:
    """more: also for a song that has other sources; they stay."""
    if "videos" not in jobs.pending_for(track.id):
        _found_note.pop(track.id, None)
        name = ACTIONS["video_more" if more else "video_find"][1]
        jobs.submit_tracks("videos", f"{name} of {track.title}", job_find_sources, [track.id], more)


@app.post("/tracks/{track_id}/find-more")
def find_more_sources(track_id: int, session: SessionDep):
    """Find more sources (song page): the page shows them under Suggestions when the search is done."""
    _search_sources(session.get(Track, track_id) or _404(), more=True)
    return _back(track_id)


@app.post("/tracks/{track_id}/picker", response_class=HTMLResponse)
def picker_open(request: Request, track_id: int, session: SessionDep):
    """Find another source / Show alternative sources: the window opens with the first of them; none: YouTube is searched."""
    track = session.get(Track, track_id) or _404()
    found = videos.alternatives(session, track)
    if not found:
        _search_sources(track)
    videos.retry_failed(session, found)
    session.commit()
    return picker_view(request, session, track)


@app.get("/tracks/{track_id}/picker", response_class=HTMLResponse)
def picker_state(request: Request, track_id: int, session: SessionDep, after: int = 0):
    """Asked every 2 s while the search runs. after: the source you saw last (Find more sources)."""
    return picker_view(request, session, session.get(Track, track_id) or _404(), after=session.get(Source, after))


@app.get("/tracks/{track_id}/picker/{source_id}", response_class=HTMLResponse)
def picker_show(request: Request, track_id: int, source_id: int, session: SessionDep):
    """Show next / Previous source: only looking."""
    return picker_view(request, session, session.get(Track, track_id) or _404(), show=session.get(Source, source_id))


@app.post("/tracks/{track_id}/picker/{source_id}/{action}", response_class=HTMLResponse)
def picker_action(request: Request, track_id: int, source_id: int, action: str, session: SessionDep,
                  overwrite: Annotated[bool, Form()] = False):
    track = session.get(Track, track_id) or _404()
    src = session.get(Source, source_id)
    if src is None or src.track_id != track_id:
        _404()
    if action in ("youtube", "local"):
        return _replaced(request, session, track, src, action == "youtube", overwrite)
    if action == "more":  # Find more sources: the ones you saw stay
        if not sources_after(session, track, src):  # (else: one that was found meanwhile)
            _search_sources(track, more=True)
        return picker_view(request, session, track, after=src)
    if action == "wrong":  # Mark wrong source: on to the next one, else the one before; none left: YouTube is searched
        following = sources_after(session, track, src)
        mark_wrong_source(session, track, src)
        left = following or videos.alternatives(session, track)[-1:]
        if not left:
            _search_sources(track)
        return picker_view(request, session, track, show=left[0] if left else None)
    _404()


def _replaced(request: Request, session: Session, track: Track, src: Source, youtube: bool, overwrite: bool) -> HTMLResponse:
    """The answer of the source window's Replace buttons. Done: the page reloads (the song is looked up with its new
    video: job_after_pick). Done, but not everything on YouTube: the song page says what. Not done: the window does."""
    if youtube and connection.offline(sure=True):
        return picker_view(request, session, track, connection.MESSAGE, show=src)
    with history.action(session, track, "video_youtube" if youtube else "video_local"):
        done, problem = replace_song(session, track, src, youtube, overwrite)
    session.commit()
    if not done:
        return picker_view(request, session, track, problem, show=src)
    if problem:
        return HTMLResponse("", headers={"HX-Redirect": _back(track.id, problem).headers["location"]})
    return HTMLResponse("", headers={"HX-Refresh": "true"})


@app.get("/tracks/{track_id}/picker/{source_id}/audio")
def picker_audio(track_id: int, source_id: int, session: SessionDep):
    """The preview in the source window: the source's audio (kept from the sound comparison, else fetched now)."""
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


@app.get("/tracks/{track_id}/picker/{source_id}/thumbnail")
def picker_thumbnail(track_id: int, source_id: int, session: SessionDep):
    """The saved picture of a source, only asked for when the window couldn't load it from YouTube."""
    src = session.get(Source, source_id)
    path = saved_thumbnail(source_thumbnails(src)) if src is not None and src.track_id == track_id else None
    return FileResponse(path, media_type="image/jpeg") if path else Response(status_code=404)


@app.post("/tracks/{track_id}/picker-link", response_class=HTMLResponse)
def picker_link(request: Request, track_id: int, session: SessionDep, url: Annotated[str, Form()] = "",
                where: Annotated[str, Form()] = "local", overwrite: Annotated[bool, Form()] = False,
                after: Annotated[int, Form()] = 0):
    """A link of your own, in the source window when nothing fits: the same two ways to replace the song."""
    track = session.get(Track, track_id) or _404()
    with history.action(session, track, "video_youtube" if where == "youtube" else "video_local"):
        src, error = read_source_link(session, track, url)
        if src is None:
            return picker_view(request, session, track, error, after=session.get(Source, after))
        if src.id != track.preferred_source_id:  # if YouTube refuses, it isn't used: the window shows it like a found one
            src.rejected, src.suggested = False, bool(src.origin)
        session.commit()
        return _replaced(request, session, track, src, where == "youtube", overwrite)


@app.post("/tracks/{track_id}/forget-wrong-sources")
def forget_wrong_sources(track_id: int, session: SessionDep):
    track = session.get(Track, track_id) or _404()
    with history.action(session, track, "sources_forget"):
        for src in videos.wrong_sources(session, track):
            videos.forget_wrong(session, src)
    session.commit()
    after_track_change(session, track)
    return _back(track_id)


@app.post("/tracks/{track_id}/merge/{other_id}")
def merge_songs(track_id: int, other_id: int, session: SessionDep, use_other_file: Annotated[bool, Form()] = False,
                youtube: Annotated[bool, Form()] = False):
    """Merge other_id into track_id (duplicates.merge), either way: the page offers both. youtube: first the song's video in
    every YouTube playlist either song's video is in (job_merge)."""
    keep, other = session.get(Track, track_id) or _404(), session.get(Track, other_id) or _404()
    if track_id == other_id:
        _404()
    if jobs.pending_for(track_id) or jobs.pending_for(other_id):
        return _back(track_id, "One of the two songs is still being worked on: try again in a moment")
    access = YouTubeAccess(foreign=youtube_access(cfg()).foreign)  # (a sign-in that ended since: the job says so)
    if youtube and merge_youtube(session, keep, other, access)[0]:
        jobs.submit_tracks("youtube", f"Merge into {keep.title}, also on YouTube", job_merge, [track_id, other_id], use_other_file,
                           quick=True)
        return _back(track_id)
    _merge(session, keep, other, use_other_file)
    return _back(track_id)


def _merge(session: Session, keep: Track, other: Track, use_other_file: bool, note=lambda: None) -> None:
    with history.action(session, keep, "dup_merge"):
        note()
        left = duplicates.merge(session, keep, other, use_other_file)
    session.commit()
    _recycle(session, left)  # before the song's file is renamed: it may take that name
    after_track_change(session, keep)
    check_duplicates()


def job_merge(ctx: jobs.JobContext, track_ids: list[int], use_other_file: bool) -> str:
    """A merge, on YouTube first (duplicates.youtube_plan), playlist by playlist: the song's video goes to the place of the old
    ones, then they are taken out. If YouTube refuses, the two songs stay as they are. track_ids: [the song that stays, the other]."""
    keep_id, other_id = track_ids

    def the_other(s: Session) -> Track:
        if (other := s.get(Track, other_id)) is None:
            raise Refused("the other song is gone")
        return other

    def plan(s: Session, keep: Track) -> list[Step]:
        lists, _none = merge_youtube(s, keep, the_other(s), YouTubeAccess())  # (as things are now, and all playlists)
        steps = []
        for pid, step in lists.items():
            old = tuple(step["remove"])
            steps += [Step(pid, step["insert"], True, place_of=old)] if step["insert"] else []
            steps += [Step(pid, video, False) for video in old]
        return steps
    with contextlib.ExitStack() as both:
        for tid in sorted(track_ids):
            both.enter_context(jobs.track_scope("youtube", tid, ctx))
        return youtube_first(ctx, "youtube", [keep_id], "dup_merge", plan,
                             lambda s, keep, note: _merge(s, keep, the_other(s), use_other_file, note),
                             lambda _n: "Merged.")


@app.post("/tracks/{track_id}/duplicate/{other_id}/{action}")
def duplicate_action(track_id: int, other_id: int, action: str, session: SessionDep):
    """Not a duplicate (the hint goes away on both songs), or taking that back."""
    if track_id == other_id or action not in ("different", "forget") or not (session.get(Track, track_id) and session.get(Track, other_id)):
        _404()
    duplicates.set_different(session, track_id, other_id, action == "different")
    session.commit()
    return _back(track_id)


def mark_wrong_source(session: Session, track: Track, src: Source) -> None:
    """Mark wrong source (song page, source window): never used or suggested again until forgotten."""
    with history.action(session, track, "source_wrong"):
        videos.mark_wrong(session, src)
        if track.preferred_source_id == src.id:
            track.preferred_source_id = None
            might_be_found_now(session, track)  # another video: other names to search with
        session.add(track)
    session.commit()
    after_track_change(session, track)


@app.post("/tracks/{track_id}/sources/{source_id}/{action}")
def source_action(track_id: int, source_id: int, action: str, session: SessionDep):
    track = session.get(Track, track_id) or _404()
    src = session.get(Source, source_id)
    if src is None or src.track_id != track_id:
        _404()
    if action == "reject":
        mark_wrong_source(session, track, src)
    elif action == "forget":  # "Forget" a wrong mark (the Wrong sources list)
        with history.action(session, track, "source_forget"):
            videos.forget_wrong(session, src)
        session.commit()
        after_track_change(session, track)
    return _back(track_id)


@app.post("/tracks/{track_id}/playlists")
def track_playlists(track_id: int, session: SessionDep, playlist_id: Annotated[int, Form()],
                    member: Annotated[bool, Form()] = False, youtube: Annotated[bool, Form()] = False):
    change_playlist(session, [session.get(Track, track_id) or _404()], playlist_id, member, youtube)
    return _back(track_id)


@app.post("/tracks/{track_id}/cover")
async def upload_cover(track_id: int, session: SessionDep, image: UploadFile, back: Annotated[str, Form()] = ""):
    track = session.get(Track, track_id) or _404()
    try:
        jpeg = normalize_cover(await image.read())
    except Exception:  # noqa: BLE001
        return _back(track_id, "That file isn't an image I can read")
    with history.action(session, track, "cover_upload"):
        track.cover_path = save_cover(get_data_dir(), track.id, jpeg)
        track.cover_source, track.updated_at = "manual", utcnow()
        search_log.close(track, "cover")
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
    batch = history.new_batch()
    for t in tracks:
        with history.action(session, t, "cover_upload", batch=batch):
            t.cover_path = save_cover(get_data_dir(), t.id, jpeg)
            t.cover_source = "manual"
            search_log.close(t, "cover")
            t.updated_at = utcnow()
            session.add(t)
    session.commit()
    sync_files_later(tracks)  # the cover goes into the files in the background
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
    counts, missing = {p.id: 0 for p in pls}, {p.id: 0 for p in pls}
    c, there = cfg(), {}  # a song's file is looked for on disk once, whatever the number of its playlists
    for pid, tid, path in session.exec(  # every playlist's songs with their file, in one query
            select(PlaylistEntry.playlist_id, Track.id, AudioFile.path)
            .join(Track, Track.id == PlaylistEntry.track_id).outerjoin(AudioFile, AudioFile.track_id == Track.id)):
        if pid not in counts:
            continue
        if tid not in there:
            there[tid] = path is not None and (c.library_path / path).exists()  # (library.file_exists)
        counts[pid] += 1
        missing[pid] += not there[tid]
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
    rows = track_views(session, c, [t for _e, t in playlist_tracks(session, playlist_id)])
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


@app.post("/playlists/{playlist_id}/link")
def playlist_link(playlist_id: int, session: SessionDep, url: Annotated[str, Form()] = ""):
    """Another YouTube playlist for this one, or none; it is read at once."""
    pl = session.get(Playlist, playlist_id) or _404()
    try:
        untracked.change_link(session, pl, url)
    except ValueError as e:
        return RedirectResponse(f"/playlists/{playlist_id}?error={quote(str(e))}", status_code=303)
    session.commit()
    if pl.origin_url and pl.checked_at is None:
        jobs.submit("untracked", f"Read the YouTube playlist of “{pl.name}”", job_check_untracked, True)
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
def playlist_track_action(playlist_id: int, track_id: int, action: str, session: SessionDep,
                          youtube: Annotated[bool, Form()] = False):
    track = session.get(Track, track_id)
    if action == "remove" and track is not None:
        change_playlist(session, [track], playlist_id, False, youtube)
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
            "yt": youtube_access(cfg()), "files_checked": last, "playlists": playlists,
            "from_youtube": bool(read), "videos_checked": min(read) if read and all(read) else None}


@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request, session: SessionDep):
    auto_check()
    return render(request, "import.html", AUDIO_EXTENSIONS=AUDIO_EXTENSIONS, STAYS=file_types.STAYS, **untracked_view(session))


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
        jobs.submit("untracked", "Check audio files and YouTube playlists", job_check_untracked)
    return render(request, "_untracked.html", **untracked_view(session))


def _chosen_playlists(session: Session, playlist_ids: list[int], new_playlist: str, same_name: str) -> list[int]:
    """The ticked playlists and the one typed in. There is one with that name: the songs go into it, or (same_name
    "new", what the Import page asks) into a new one, "name (2)"."""
    ids = list(playlist_ids)
    if new_playlist.strip():
        pl = create_playlist(session, free_playlist_name(session, new_playlist)) if same_name == "new" \
            else untracked.playlist_named(session, new_playlist)
        ids.append(pl.id)
        session.commit()
    return ids


@app.post("/import/untracked", response_class=HTMLResponse)
def import_untracked(request: Request, session: SessionDep, ids: Annotated[list[int], Form()] = [],
                     only: Annotated[int | None, Form()] = None, playlist_ids: Annotated[list[int], Form()] = [],
                     new_playlist: Annotated[str, Form()] = "", same_name: Annotated[str, Form()] = ""):
    """Import one untracked song (its button: `only`) or the ticked ones."""
    chosen = [only] if only else ids
    n = len(untracked.songs_of(untracked.listed(session, cfg(), names=False), chosen))  # (not a song's second file)
    if n:
        jobs.submit("import", f"Import {n} untracked song{'' if n == 1 else 's'}",
                    job_import_untracked, chosen, _chosen_playlists(session, playlist_ids, new_playlist, same_name))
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
        raise HTTPException(400, "Not an audio file LibSync can import")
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
                 new_playlist: Annotated[str, Form()] = "", same_name: Annotated[str, Form()] = ""):
    """The picked files are all here: import them."""
    count = sum(1 for p in _batch_dir(batch).glob("*/*") if p.is_file())
    if count:
        jobs.submit("import", f"Import {count} file{'' if count == 1 else 's'}", job_import_files, batch,
                    _chosen_playlists(session, playlist_ids, new_playlist, same_name))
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
    shown = jobs.recent_jobs(session, also=http.waiting_for_the_hour())
    return render(request, "_jobs.html", jobs=shown, stopping=jobs.stopping, times={j.id: time_left.text(j) for j in shown})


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


@app.post("/jobs/follow-up/drop", response_class=HTMLResponse)
def drop_follow_up(request: Request, session: SessionDep):
    """Drop: the songs that would follow stay Incomplete."""
    follow_up.drop()
    return jobs_panel(request, session)


@app.post("/jobs/{job_id}/stop", response_class=HTMLResponse)
def stop_job(request: Request, job_id: int, session: SessionDep):
    """✕ Stop: a running job stops after the song it is on (that song stays as it was); a queued one never starts."""
    jobs.cancel(job_id)
    return jobs_panel(request, session)


@app.get("/outage/{job_id}", response_class=HTMLResponse)
def outage_window(request: Request, job_id: int):
    """What the outage window shows; empty: the job has nothing to decide any more."""
    now = outages.state(job_id)
    return render(request, "_outage.html", o=now) if now else HTMLResponse("")


@app.post("/outage/{job_id}")
def outage_answer(job_id: int, choice: Annotated[str, Form()]):
    """Your answer in the outage window: wait | continue | stop."""
    outages.answer(job_id, choice)
    return Response(status_code=204)


@app.get("/sign-in-window/{job_id}", response_class=HTMLResponse)
def sign_in_window(request: Request, job_id: int):
    """What the sign-in window shows; empty: the job doesn't wait for a sign-in any more."""
    now = sign_in.state(job_id)
    return render(request, "_sign_in_window.html", o=now) if now else HTMLResponse("")


@app.post("/sign-in-window/{job_id}")
def sign_in_answer(job_id: int, choice: Annotated[str, Form()]):
    """Your answer in the sign-in window: sign_in (Google's page is open now) | cancel."""
    sign_in.answer(job_id, choice)
    return Response(status_code=204)


# ---------------- the app itself: health, Quit, Restart ----------------

@app.get("/app/health")
def app_health():
    """For the launcher (is LibSync running? is a job running: closing the window, the tray's tooltip; does a job ask
    what to do about a silent service or an ended sign-in: the notification) and the
    Restart page (is the new server up?). Opens the database only while a job runs."""
    job = None
    if (now := jobs.running()) is not None:
        with _session() as s:
            row = s.get(Job, now[0])
        label = jobs.running_label() or now[1]
        alone = row is not None and label == now[1]  # (several jobs: no count)
        job = {"label": label, "progress": row.progress if alone else 0, "total": row.total if alone else 0}
    return {"app": "LibSync", "pid": os.getpid(), "job": job, "question": sign_in.question() or outages.question()}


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
    if choice == "new":
        start_library(path)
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


def _library_problem(at: str, problem: str, folder: str) -> RedirectResponse:
    """Back to Settings, Library: why it can't be done, in the part it was asked in (open | create | move), with the folder
    you gave."""
    return RedirectResponse("/settings?" + urlencode({"tab": "library", "problem": problem, "at": at, "folder": folder}), status_code=303)


@app.post("/library/open", response_class=HTMLResponse)
def library_open(request: Request, folder: Annotated[str, Form()]):
    """Open another library: a folder with a .libsync. Any other: "Create another library" opens with that folder."""
    path = Path(folder.strip().strip('"'))
    choice = library_dir.welcome_choice(path)
    if choice in ("existing", "new") and path.resolve() == cfg().library_path.resolve():
        choice = "That is the library that is open now."
    if choice == "new":
        return RedirectResponse("/settings?" + urlencode({"tab": "library", "ask_new": str(path)}), status_code=303)
    if choice != "existing":
        return _library_problem("open", choice, str(path))
    library_dir.set_library_root(path)
    return _restart_into(request)


@app.post("/library/create", response_class=HTMLResponse)
def library_create(request: Request, folder: Annotated[str, Form()], keys: Annotated[bool, Form()] = False,
                   sure: Annotated[str, Form()] = ""):
    """Create another library and open it. keys: it gets the keys of this one. sure: the folder whose warning (music or a
    .libsync without a database in it: still syncing?) was on the page."""
    path = Path(folder.strip().strip('"'))
    choice = library_dir.welcome_choice(path)
    if choice == "existing":
        choice = "There is a library in that folder already. Use \"Open another library\"."
    if choice != "new":
        return _library_problem("create", choice, str(path))
    q = library_dir.new_library_question(path)
    if (q["music"] or q["has_data_dir"]) and sure != str(path):
        return RedirectResponse("/settings?" + urlencode({"tab": "library", "ask_new": str(path), "keys": int(keys)}), status_code=303)
    start_library(path, keys_of(cfg()) if keys else None)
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
        return _library_problem("move", problem, str(new))
    jobs.submit("move", f"Move the library to {new}", job_move_library, str(new))
    return RedirectResponse("/settings?tab=library", status_code=303)


@app.post("/app/shortcuts")
def app_shortcuts(action: Annotated[str, Form()], folder: Annotated[str, Form()] = "",
                  link: Annotated[str, Form()] = ""):
    """Settings → App → Shortcuts (music_organizer/install.py; setup.bat makes the desktop and Start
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
    return RedirectResponse("/settings?" + urlencode({"tab": "app", "shortcut_note": note}), status_code=303)


@app.post("/app/open-folder")
def app_open_folder(which: Annotated[str, Form()]):
    """The "Open" buttons on the Settings page: a folder in Explorer."""
    folders = {"library": cfg().library_path, "data": get_data_dir(), "computer": local_dir(),
               "logs": local_dir() / "logs", "app": PROJECT_ROOT}
    folder = folders.get(which)
    if folder is None or not folder.exists():
        raise HTTPException(404, "No such folder")
    procs.popen(["explorer", str(folder)])
    return Response(status_code=204)


def tools_coming() -> set[str]:
    """The programs being downloaded now or waiting for their turn (the page then says so instead of offering it again)."""
    with Session(get_engine()) as s:
        labels = set(s.exec(select(Job.label).where(Job.kind == "tool", Job.status.in_(("queued", "running")))))
    return {name for name in tools.TOOLS if f"Download {name}" in labels}


@app.get("/app/tool-wait")
def app_tool_wait(name: str = ""):
    """Asked every few seconds by "Downloading…": nothing while the download runs, then the page reloads (so it
    shows the program as found, or the button again after a failure; the jobs panel says why)."""
    if name in tools_coming():
        return Response(status_code=204)
    return Response(status_code=200, headers={"HX-Refresh": "true"})


@app.post("/app/close-deno-banner")
def app_close_deno_banner(request: Request):
    """Close on the Library page's "Deno wasn't found" (Settings and the introduction still recommend it)."""
    c = cfg()
    c.deno_banner_closed = True
    save_config(c)
    return RedirectResponse(_back_path(request), status_code=303)


@app.post("/app/download-tool")
def app_download_tool(request: Request, name: Annotated[list[str], Form()]):
    """Download ffmpeg / fpcalc / Deno into this computer's tools folder (services/tools.py); progress in the jobs panel."""
    if any(n not in tools.TOOLS for n in name):
        raise HTTPException(404, "No such program")
    coming = tools_coming()
    for n in dict.fromkeys(name):
        if n not in coming:
            jobs.submit("tool", f"Download {n}", tools.job_download_tool, n)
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
    return _restart_into(request, _back_path(request))


# ---------------- alternative names ----------------

_names_cache: tuple[int, dict] = (-1, {})  # (version of the alias tables, {what: its value})


def _names_kept(what, work):
    """The Names page's slow parts (the hints, My corrections), kept until an alternative name or a "not the same"
    changes (rows_service.changes.version)."""
    global _names_cache
    version = rows_service.changes.version("alias", "aliaspair")
    if _names_cache[0] != version:
        _names_cache = (version, {})
    kept = _names_cache[1]
    if what not in kept:
        kept[what] = work()
    return kept[what]


@app.get("/names", response_class=HTMLResponse)
def names_page(request: Request, session: SessionDep, kind: str = "artist", q: str = "", ask: str = "",
               ask_name: str = "", ask_how: str = "spelling", ask_kind: str = ""):
    kept, forbidden = _names_kept("corrections", lambda: alias_service.corrections(session))
    songs: dict[int, Track] | None = None  # song titles: whose they are (read only when a title is shown)

    def song_of(k: str) -> Track | None:
        nonlocal songs
        sid = alias_service.song_id(k)
        if sid is None:
            return None
        if songs is None:
            songs = {t.id: t for t in session.exec(select(Track))}
        return songs.get(sid)
    if kind == "corrections":  # what you took apart or removed, with a way back
        return render(request, "names.html", kind=kind, q="", kinds=alias_service.KINDS, kept=kept,
                      forbidden=forbidden, corrections_count=len(kept) + len(forbidden), song_of=song_of)
    kind = kind if kind in alias_service.KINDS else "artist"
    stmt = select(Alias).where(Alias.kind.startswith("title:")) if kind == "title" else select(Alias).where(Alias.kind == kind)
    rows = list(session.exec(stmt))
    if kind == "title":
        rows = [a for a in rows if song_of(a.kind) is not None]

    def order(a: Alias) -> tuple:  # alphabetical, whatever the case; a song's artist tells two 'Again' apart
        song = song_of(a.kind)
        return (a.canonical.casefold(), a.canonical, (song.artist or "").casefold() if song else "", a.kind,
                a.name.casefold(), a.name)
    rows.sort(key=order)
    if q.strip():  # not only exact spellings, best matches first (services/search.py)
        scored = [(search.score(q, [a.canonical, a.name, *([song_of(a.kind).artist] if song_of(a.kind) else [])]), a)
                  for a in rows]
        rows = [a for s, a in sorted(scored, key=lambda x: -x[0]) if s]
    groups: dict[tuple[str, str], list[Alias]] = {}
    for a in rows[:5000]:
        groups.setdefault((a.kind, a.canonical), []).append(a)
    # A library name without other names: why it is kept (Names page note)
    apart: dict[tuple[str, str], list[str]] = {}
    for k, one, other in kept:
        apart.setdefault((k, one), []).append(other)
        apart.setdefault((k, other), []).append(one)
    alone = {g: apart.get(g, []) for g, items in groups.items()
             if all(alias_service.key(a.name) == alias_service.key(g[1]) for a in items)}
    hints = []  # (kind, library name, other library name, why)
    if not q.strip():
        per_kind = Counter(k for k, _ in groups)  # titles: a song with two groups
        for k in ([k for k, n in per_kind.items() if n > 1] if kind == "title" else [kind]):
            hints += [(k, *h) for h in _names_kept(("hints", k), lambda k=k: alias_service.hints(session, k))]
    # A name that already belongs to another group ("Change spelling", "is also called"): asked first
    ask_kind = ask_kind if alias_service.valid_kind(ask_kind) else kind
    other = alias_service.other_group(session, ask_kind, ask, ask_name) if ask and ask_name else None
    if other and ask_how != "spelling":  # its library name: the groups merge; another of its names: only it moves
        ask_how = "merge" if alias_service.key(other) == alias_service.key(ask_name) else "move"
    merge_ask = {"kind": ask_kind, "canon": ask, "name": ask_name.strip(), "other": other, "how": ask_how,
                 "names": alias_service.names(session, ask_kind, other)[1:]} if other else None
    library_names = sorted({a.canonical for a in rows}, key=lambda n: (n.casefold(), n)) if kind != "title" else []
    return render(request, "names.html", kind=kind, q=q, groups=groups, kinds=alias_service.KINDS, hints=hints,
                  library_names=library_names, corrections_count=len(kept) + len(forbidden), merge_ask=merge_ask,
                  song_of=song_of, alone=alone)


def _back_to_names(request: Request, kind: str, **ask: str) -> RedirectResponse:
    """Back to the Names page as it was: the same tab and search. ask: a question to show there (about a name of
    `kind`: the song a title belongs to)."""
    ref = urlsplit(request.headers.get("referer", ""))
    query = [(k, v) for k, v in parse_qsl(ref.query) if not k.startswith("ask")] if ref.path == "/names" else []
    ask = {**ask, "ask_kind": kind} if ask else ask
    tab = alias_service.field(kind) if alias_service.valid_kind(kind) else "artist"
    return RedirectResponse("/names?" + urlencode([*(query or [("kind", tab)]), *ask.items()]), status_code=303)


@app.get("/names/songs", response_class=HTMLResponse)
def names_songs(request: Request, session: SessionDep, song_q: str = ""):
    """Song titles tab: the songs that best match what is typed, to pick the one a name is added to."""
    found = search.filter_tracks(session, song_q, list(session.exec(select(Track)))) if song_q.strip() else []
    return render(request, "_names_songs.html", songs=found[:8], q=song_q.strip())


@app.post("/names")
def names_add(request: Request, session: SessionDep, kind: Annotated[str, Form()], name: Annotated[str, Form()],
              canonical: Annotated[str, Form()] = "", confirmed: Annotated[str, Form()] = "",
              track_id: Annotated[str, Form()] = ""):
    """"X is also called Y". A Y that belongs to another group is asked about first (`confirmed`): the library
    name of that group merges the two, another of its names moves alone. track_id (Song titles tab): the song
    picked; Y becomes a name of its title."""
    if kind == "title":
        track = session.get(Track, int(track_id)) if track_id.isdigit() else None
        if track is None or not track.title:
            return _back_to_names(request, kind)
        kind, canonical = alias_service.title_kind(track), track.title
    canonical, name = canonical.strip(), name.strip()
    if alias_service.valid_kind(kind) and canonical and name:
        other = alias_service.other_group(session, kind, canonical, name)
        if other and not confirmed:
            return _back_to_names(request, kind, ask=canonical, ask_name=name, ask_how="add")
        if other and alias_service.key(other) == alias_service.key(name):
            _names_changed(session, alias_service.merge(session, kind, other, canonical))
            return _back_to_names(request, kind)
        if other:
            alias_service.leave_group(session, kind, name)
        alias_service.add(session, kind, canonical, [name], "manual")
        session.commit()
    return _back_to_names(request, kind)


def _names_changed(session: Session, changed: list | None) -> None:
    """Songs renamed from the Names page: their files and the playlists follow (in the background)."""
    session.commit()
    if changed:
        sync_files_later(changed)


@app.post("/names/spelling")
def names_spelling(request: Request, session: SessionDep, kind: Annotated[str, Form()], canonical: Annotated[str, Form()],
                   name: Annotated[str, Form()], confirmed: Annotated[str, Form()] = ""):
    """"Change spelling": the library name is written this way from now on (another name is added and chosen).
    A name that belongs to another group would merge the two: the page asks first (`confirmed`)."""
    if alias_service.valid_kind(kind):
        if not confirmed and alias_service.other_group(session, kind, canonical, name):
            return _back_to_names(request, kind, ask=canonical, ask_name=name)
        _names_changed(session, alias_service.respell(session, kind, canonical, name))
    return _back_to_names(request, kind)


@app.post("/names/allow")
def names_allow(request: Request, session: SessionDep, kind: Annotated[str, Form()], one: Annotated[str, Form()],
                other: Annotated[str, Form()]):
    """My corrections tab: forget a "not the same" / a removed name."""
    if alias_service.valid_kind(kind):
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
                   if alias_service.valid_kind(kind) else None)
    return _back_to_names(request, kind)


@app.post("/names/forget")
def names_forget(request: Request, session: SessionDep, kind: Annotated[str, Form()], canonical: Annotated[str, Form()]):
    """✕ on a library name: forget the whole group. No song changes."""
    if alias_service.valid_kind(kind):
        alias_service.remove_group(session, kind, canonical)
        session.commit()
    return _back_to_names(request, kind)


@app.post("/names/different")
def names_different(request: Request, session: SessionDep, kind: Annotated[str, Form()], one: Annotated[str, Form()],
                    other: Annotated[str, Form()]):
    """"Not the same" on a hint: never joined automatically, never suggested again."""
    if alias_service.valid_kind(kind):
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
    """Songs whose artist/title aren't in the clean format yet (comma list, no feat. in the title...). Not a song
    whose names are what an undone clean-up put back: you want them as they are (a variant that no longer exists is
    cleaned up all the same)."""
    kept = _undone_cleanups(session)
    todo = []
    for t in session.exec(select(Track)):
        artist, title = finalize(t.artist, t.title, t.variant)
        if t.variant in VARIANTS and any(all(getattr(t, f) == v for f, v in names.items()) for names in kept.get(t.id, [])):
            continue
        if artist != t.artist or (title != t.title and not t.is_locked("title")) or t.variant not in VARIANTS:
            todo.append(t.id)
    return todo


def _undone_cleanups(session: Session) -> dict[int, list[dict[str, str]]]:
    """Per song, the names each undone format clean-up put back (field -> value)."""
    out: dict[int, list[dict[str, str]]] = {}
    for act in session.exec(select(Action).where(Action.key == "cleanup", Action.undone_by != None)):  # noqa: E711
        names = {r.field: r.old_value for r in history.rows_of(session, act) if r.kind == "field"}
        if names and not history.in_effect(session, act):
            out.setdefault(act.track_id, []).append(names)
    return out


def job_artist_cleanup(ctx: jobs.JobContext, track_ids: list[int]) -> str:
    c = cfg()
    for i, tid in enumerate(track_ids, start=1):
        with _session() as s, jobs.track_scope("cleanup", tid, ctx):
            t = s.get(Track, tid)
            if t is None:
                continue
            ctx.progress(i - 1, len(track_ids), t.title)
            with history.action(s, t, "cleanup", origin="auto") as rec:
                if t.variant not in VARIANTS:  # no longer a variant: "acoustic" is Instrumental now, "8d" nothing
                    t.variant = OLD_VARIANTS.get(t.variant, "original")
                    t.db_dirty = True
                    rec.origins["variant"] = "cleanup"
                artist, title = finalize(t.artist, t.title, t.variant)
                if title != t.title and not t.is_locked("title"):
                    set_field(s, t, "title", title, origin="cleanup")
                # format-only change: applied even to a locked artist (it stays locked; nothing to check again)
                set_field(s, t, "artist", artist, origin="cleanup", force=True)
            sync_track_file(s, t, c)
            s.commit()
    request_export()
    return f"Cleaned up {len(track_ids)} artist fields (comma lists, featured artists and remixers added)."


# ---------------- your YouTube account (Settings → Setup) ----------------

def _imported_playlists(session: Session) -> list[str]:
    """The links of the playlists that come from YouTube."""
    return list(session.exec(select(Playlist.origin_url).where(Playlist.origin_url != "").order_by(Playlist.name)))


def account_view(who: dict | None) -> dict | None:
    """The sign-in as Settings shows it: youtube_account.account, its playlists by their names here."""
    if who is None:
        return None
    with _session() as s:
        names = {youtube_account.playlist_id(p.origin_url): p.name
                 for p in s.exec(select(Playlist).where(Playlist.origin_url != "").order_by(Playlist.name))}
    return who | {k: [name for pid, name in names.items() if pid in who.get(k, ())] for k in ("editable", "foreign")} | {
        "ends": datetime.fromisoformat(who["ends"]) if who.get("ends") else None}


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
        with _session() as s:
            who = youtube_account.finish(cfg(), code, state, error, _imported_playlists(s))
    except youtube_account.AccountError as e:
        sign_in.failed(str(e))
        return _browser_note("The sign-in didn't work", str(e))
    if who["problem"]:
        return _browser_note("Signed in, but something is missing", who["problem"])
    if who.get("unchecked"):
        return _browser_note("Signed in", f"LibSync couldn't read yet which playlists are yours: {who['unchecked']}")
    return _browser_note("Signed in", f"LibSync can now change the playlists of {who['channel']}.")


def _browser_note(title: str, text: str) -> HTMLResponse:
    return HTMLResponse(templates.get_template("youtube_note.html").render(title=title, text=text))


@app.get("/app/youtube/status", response_class=HTMLResponse)
def youtube_status(request: Request):
    return render(request, "_youtube_account.html", account=account_view(youtube_account.account(cfg())))


@app.get("/app/youtube/notice", response_class=HTMLResponse)
def youtube_notice(request: Request):
    """The banner of every page: Google ended the sign-in, or does within a day."""
    return render(request, "_youtube_notice.html")


@app.post("/app/youtube/notice/close", response_class=HTMLResponse)
def youtube_notice_close(request: Request, soon: Annotated[bool, Form()] = False):
    """soon: the banner was the one that the sign-in is about to end; the one that it has ended comes all the same."""
    youtube_account.close_notice(cfg(), soon)
    return youtube_notice(request)


@app.post("/app/youtube/test", response_class=HTMLResponse)
def youtube_test(request: Request):
    """"Test again", and when Settings opens: ask YouTube who is signed in and which imported playlists are theirs."""
    with _session() as s:
        links = _imported_playlists(s)
    try:
        who = youtube_account.refresh_account(cfg(), links)
    except youtube_account.AccountError:
        return youtube_status(request)  # signed out meanwhile: the status says so
    return render(request, "_youtube_account.html", account=account_view(who))


@app.post("/app/youtube/disconnect")
def youtube_disconnect():
    youtube_account.disconnect(cfg())
    return RedirectResponse("/settings?tab=setup", status_code=303)


SETTINGS_TABS = {"setup": "Setup", "library": "Library", "app": "App", "names": "Names"}


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, problem: str = "", tab: str = "setup", shortcut_note: str = "",
                  ask_new: str = "", storage_note: str = "", at: str = "open", folder: str = "", keys: bool = True):
    """Tabs by topic (SETTINGS_TABS). Where a setting is saved: config.COMPUTER_FIELDS; the page says it.
    problem, at, folder: _library_problem. ask_new: that folder has no library yet (keys: as you ticked it)."""
    c = cfg()
    status, account = tools.status(c), youtube_account.account(c)
    tab = "library" if problem or ask_new else tab if tab in SETTINGS_TABS else "setup"
    return render(request, "settings.html", c=c, AUDIO_FORMATS=AUDIO_FORMATS, tools=status,
                  tabs=SETTINGS_TABS, programs=setup.programs(status), setup=setup.features(c, status, account), has_keys=bool(keys_of(c)),
                  coming=tools_coming(), problem=problem, account=account_view(account), check_account=True,
                  ENABLE_API=youtube_account.ENABLE_API, computer_country=countries.label(windows_country()),
                  countries=countries.labels(),
                  library_data=LIBRARY_DATA, computer_dir=local_dir(), shortcuts=install.made(),
                  shortcut_note=shortcut_note, storage_note=storage_note, tab=tab,
                  new_library=library_dir.new_library_question(Path(ask_new)) if ask_new else None,
                  at="create" if ask_new else at if problem else "", folder=ask_new or folder, copy_keys=keys)


@app.get("/settings/setup-state", response_class=HTMLResponse)
def settings_setup_state(request: Request):
    """What is set up now, after a setting was saved or you signed in: put into the open page (hx-swap-oob)."""
    c = cfg()
    status = tools.status(c)
    return render(request, "_setup_state.html", programs=setup.programs(status), setup=setup.features(c, status, youtube_account.account(c)))


@app.get("/settings/storage", response_class=HTMLResponse)
def settings_storage(request: Request):
    """The sizes, when the tab is open: the whole folder is read."""
    lines, total = storage.lines()
    return render(request, "_storage.html", lines=lines, total=total, size_text=storage.size_text)


@app.post("/settings/storage/clear")
def settings_storage_clear(what: Annotated[str, Form()]):
    if what not in ("window", "undo", "previews", "answers", "logs"):
        _404()
    return RedirectResponse("/settings?" + urlencode({"tab": "app", "storage_note": storage.clear(what)}), status_code=303)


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
            elif f.name == "country":  # "Germany (DE)", "germany" or "de" -> "DE"
                code = countries.code_of(val)
                if code is None:
                    return JSONResponse({"error": f"no such country: {val} (pick one from the list, or leave it empty "
                                                  "for this computer's)"}, status_code=400)
                current[f.name] = code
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
    if new.region() != old.region():  # other videos may be blocked here: the next automatic check asks again
        (local_dir() / videos.ACCOUNT_CHECK_STAMP).unlink(missing_ok=True)
    renaming = (old.folder_template, old.filename_template, old.filename_templates) != \
        (new.folder_template, new.filename_template, new.filename_templates)
    if renaming:
        rename_all()
    return JSONResponse({"ok": True, "renaming": renaming, "country": countries.label(new.country)})


# ---------------- online services ----------------

def _services_ctx() -> dict:
    n, size = answers.size()
    return {"services": http.status_report(), "kept": {"answers": n, "mb": size / 1e6,
                                                       "search_days": answers.SEARCH_AGE // answers.DAY,
                                                       "entry_days": answers.ENTRY_AGE // answers.DAY}}


@app.get("/services", response_class=HTMLResponse)
def services_page(request: Request):
    return render(request, "services.html", **_services_ctx())


@app.post("/services/check", response_class=HTMLResponse)
def services_check(request: Request):
    """"Check now": ask every service one small question, then show the list again."""
    http.check_all()
    return render(request, "_services.html", **_services_ctx())


@app.post("/services/forget-answers")
def services_forget_answers():
    """Clear the kept answers (metadata/answers.py): every song's next search asks the databases again."""
    answers.clear()
    return RedirectResponse("/services", status_code=303)


# ---------------- utils ----------------

def _404():
    raise HTTPException(status_code=404)


def _back(track_id: int, error: str = "", note: str = "") -> RedirectResponse:
    url = f"/tracks/{track_id}" + (f"?error={quote(error)}" if error else f"?note={quote(note)}" if note else "")
    return RedirectResponse(url, status_code=303)
