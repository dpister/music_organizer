"""What LibSync notes about a song in its file (the LIBSYNC tag, JSON), besides the names and the link: a song that was
deleted and is imported again from its file is the song it was.

{"v": 1,
 "audio": "youtube:<id>",      the source the sound came from, if it isn't the song's video (SOURCE_ID)
 "sources": [{"id": ..., "title", "channel", "length", "origin", "replacement", "state", "reason", "url"}],
 "db_only": true,              "Approve DB" without "Approve Data" (before it was kept, approving the DB approved both)
 "song": {...}}                the columns in KEPT that aren't empty: Info, hints, locks, approvals, database entry

`pack` writes it (library.tag_data_for), `unpack` reads it, `restore_sources` / `restore_song` apply it (importers/files.py).
A file without it (yt-dlp, older files) has only its link, which is taken as right. The file may come from anywhere:
nothing in it is trusted to have the right type."""
from __future__ import annotations

import json
import re
from typing import Any

from sqlmodel import Session, select

from music_organizer.db.models import EDITABLE_FIELDS, AudioFile, Source, Track
from music_organizer.services import automatic, search_log, verified
from music_organizer.sources.ytdlp import set_video_state, watch_url

VERSION = 1
# Columns of Track; title, artist, series, category, variant and year are in the file's ordinary tags.
KEPT = ("theme", "series_id", "category_source", "name_source", "name_source_url", "locked_fields", "hinted_fields",
        "user_approved", "db_status", "db_source", "db_id", "db_url", "db_note", "db_cover_url", "db_dirty", "db_rejected",
        "data_status", "data_note", "data_approved", "cover_source", "file_tags", "local_only", "incomplete", "auto_values",
        "data_open")
_TYPES = {"series_id": int, "file_tags": dict, "incomplete": dict, "auto_values": dict, "data_open": dict, "locked_fields": list, "hinted_fields": list, "db_rejected": list}
_TYPES |= dict.fromkeys(("user_approved", "db_dirty", "data_approved", "local_only"), bool)
_ORIGINS, _STATES = ("", "search", "link", "merge"), ("gone", "blocked", "members", "age")
_ID = re.compile(r"(\w+):(\S+)")


def key(src: Source) -> str:
    return f"{src.platform}:{src.external_id}"


def pack(session: Session, track: Track, video: Source | None, f: AudioFile | None) -> str:
    """The tag's text. The same song gives the same text: a check compares it."""
    info: dict[str, Any] = {"v": VERSION}
    audio = session.get(Source, f.source_id) if f is not None and f.source_id else None
    if audio is not None and (video is None or audio.id != video.id):
        info["audio"] = key(audio)
    sources = []
    for s in session.exec(select(Source).where(Source.track_id == track.id).order_by(Source.id)):
        if s.suggested or s.rejected:
            continue
        about = {"id": key(s), "title": s.title, "channel": s.uploader, "length": s.duration, "origin": s.origin,
                 "replacement": s.replacement, "state": s.video_state, "reason": s.unavailable_reason if s.video_state else "",
                 "url": "" if s.platform == "youtube" else s.url}
        sources.append({k: v for k, v in about.items() if v})
    if sources:
        info["sources"] = sources
    info["song"] = {k: v for k in KEPT if (v := getattr(track, k))}
    if track.user_approved and not track.data_approved:
        info["db_only"] = True
    return json.dumps(info, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def unpack(text: str) -> dict[str, Any]:
    """{} without the tag, or when it can't be read. "sources" and "song" are there otherwise."""
    try:
        info = json.loads(text) if text else {}
    except ValueError:
        return {}
    if not isinstance(info, dict) or not isinstance(info.get("v"), int):
        return {}
    sources, song = info.get("sources"), info.get("song")
    return {"audio": _text(info.get("audio")), "song": song if isinstance(song, dict) else {},
            "db_only": info.get("db_only") is True,
            "sources": [u for u in (sources if isinstance(sources, list) else [])
                        if isinstance(u, dict) and _ID.fullmatch(_text(u.get("id")))]}


def youtube_ids(info: dict[str, Any]) -> list[str]:
    """The YouTube videos of the song."""
    return [m[1] for u in info.get("sources", []) if (m := re.fullmatch(r"youtube:([\w-]{11})", u["id"]))]


def find_source(session: Session, name: str) -> Source | None:
    """"youtube:<id>" → the source the library knows."""
    platform, _, external_id = name.partition(":")
    return session.exec(select(Source).where(Source.platform == platform, Source.external_id == external_id)).first()


def restore_sources(session: Session, track: Track, info: dict[str, Any], new: bool) -> None:
    """The song's other sources are known again. A source another song has stays there. new: the song was made by this
    import, so the sources it has already (its video) get what the file says too."""
    for u in info["sources"]:
        src = find_source(session, u["id"])
        if src is not None and (src.track_id != track.id or not new):
            continue
        made = src is None
        if made:
            platform, _, external_id = u["id"].partition(":")
            url = watch_url(external_id) if platform == "youtube" else _link(u.get("url"))
            if not url:
                continue
            src = Source(track_id=track.id, platform=platform, external_id=external_id, url=url)
        src.title, src.uploader = src.title or _text(u.get("title")), src.uploader or _text(u.get("channel"))
        length = u.get("length")
        if src.duration is None and isinstance(length, (int, float)):
            src.duration = length
        src.origin = u["origin"] if u.get("origin") in _ORIGINS else ""
        src.replacement, src.suggested = u.get("replacement") is True, False
        if (made or src.last_checked is None) and u.get("state") in _STATES:
            set_video_state(src, u["state"], _text(u.get("reason")))
            src.last_checked = None  # (what it was then)
        session.add(src)
    session.flush()


def restore_song(track: Track, info: dict[str, Any], tags: Any) -> bool:
    """A new song gets the names in the file's tags, and its Info, hints, locks, approvals and database entry. Returns
    False if the file has none of it."""
    song = info["song"]
    if not song:
        return False
    for name in KEPT:
        kind = _TYPES.get(name, str)
        value = song.get(name)
        if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
            value = None if name == "series_id" else kind()
        if kind is list:
            value = [v for v in value if isinstance(v, str) and (name == "db_rejected" or v in EDITABLE_FIELDS)]
        if name in ("db_url", "db_cover_url", "name_source_url"):
            value = _link(value)
        if name == "incomplete":
            value = search_log.clean(value)
        if name == "auto_values":
            value = automatic.clean(value)
        if name == "data_open":
            value = verified.clean(song.get(name))
        setattr(track, name, value)
    if track.db_status == "unavailable":
        track.db_status = ""
    if track.user_approved and not info["db_only"]:
        track.data_approved = True
    track.title, track.artist, track.series = tags.title or track.title, tags.artist, tags.album
    track.category, track.variant = tags.genre or track.category, tags.variant or track.variant
    track.year = tags.year
    return True


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _link(value: Any) -> str:
    return value if isinstance(value, str) and re.match(r"https?://", value) else ""
