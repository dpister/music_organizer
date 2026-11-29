"""Database models.

Track  = the song itself (stable forever, what playlists point to)
Source = one upload of a song (a YouTube video etc.); can die, can be replaced
AudioFile = the file on disk for a track
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, Column, UniqueConstraint
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# Fields the user can edit and lock.
EDITABLE_FIELDS = ("title", "artist", "series", "theme", "category", "variant", "year")


class Track(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    title: str = ""
    artist: str = ""
    series: str = ""  # anime / game / album the song belongs to
    category: str = "Music"
    variant: str = "original"
    # What the song is for its series: "OP1", "ED2", "OST", "Insert Song"... (shown as "Info")
    theme: str = ""
    # Where the category came from: detected (real signal: OP/ED marker, anime database) | guess | playlist
    # (a playlist's default) | manual. Playlist defaults only ever replace "" / guess / playlist.
    category_source: str = ""
    year: str = ""
    cover_path: str | None = None  # relative to data dir
    preferred_source_id: int | None = None
    # Fields edited by hand: automation never overwrites these.
    locked_fields: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    locked: bool = False  # freeze the whole track
    needs_review: bool = False
    # Where the name came from: "YouTube title", "AnimeThemes", "MyAnimeList", "AniList", "manual", ...
    name_source: str = ""
    # Database check: "" (never checked) | matched | doubt (found, but length/variant disagrees)
    #                 | not_found | unavailable (databases unreachable)
    db_status: str = ""
    db_source: str = ""  # Deezer / MusicBrainz / AnimeThemes ...
    db_id: str = ""
    db_url: str = ""
    db_note: str = ""
    db_cover_url: str = ""
    db_checked_at: datetime | None = None
    db_dirty: bool = False  # name changed since the last check
    # Entries the user said are wrong ("Mark as not found"): never matched again.
    db_rejected: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    # Explicit approval by the user. needs_review = not (database match or user_approved).
    user_approved: bool = False
    cover_source: str = ""  # database | youtube | manual | none (user chose no cover)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    def is_locked(self, field_name: str) -> bool:
        return self.locked or field_name in (self.locked_fields or [])


class Source(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("platform", "external_id"),)

    id: int | None = Field(default=None, primary_key=True)
    track_id: int = Field(foreign_key="track.id", index=True)
    platform: str = "youtube"
    external_id: str
    url: str
    # Snapshot taken when first seen - survives the video being deleted.
    title: str = ""
    uploader: str = ""
    channel_id: str = ""
    duration: float | None = None
    description: str = ""
    thumbnail_url: str = ""
    view_count: int | None = None
    upload_date: str = ""
    best_abr: float | None = None
    best_acodec: str = ""
    alive: bool = True
    unavailable_reason: str = ""
    rejected: bool = False  # user said "wrong song": never suggest again
    last_checked: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)


class AudioFile(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    track_id: int = Field(foreign_key="track.id", index=True, unique=True)
    source_id: int | None = Field(default=None, foreign_key="source.id")
    path: str  # relative to library root, posix separators
    format: str = ""
    bitrate: float | None = None
    size: int | None = None
    fingerprint: str | None = None
    tagged_playlists: str = ""  # last value written to the PLAYLISTS tag
    created_at: datetime = Field(default_factory=utcnow)


class Playlist(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True)
    origin_url: str = ""  # YouTube playlist it was imported from, if any
    # Category for songs whose own category is only a guess (most playlists are one kind of music).
    default_category: str = ""
    created_at: datetime = Field(default_factory=utcnow)


class PlaylistEntry(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("playlist_id", "track_id"),)

    id: int | None = Field(default=None, primary_key=True)
    playlist_id: int = Field(foreign_key="playlist.id", index=True)
    track_id: int = Field(foreign_key="track.id", index=True)
    position: int = 0


class ChangeLog(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    track_id: int = Field(foreign_key="track.id", index=True)
    field: str
    old_value: str = ""
    new_value: str = ""
    origin: str = "manual"  # manual | import | download | undo | enrich ...
    undone: bool = False
    created_at: datetime = Field(default_factory=utcnow)


class Job(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    kind: str
    label: str = ""
    status: str = "queued"  # queued | running | done | failed
    progress: int = 0
    total: int = 0
    message: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None


class Alias(SQLModel, table=True):
    """Alternative names: romaji / English / native script, old artist names, typos...
    `name` -> `canonical` (the name used in the library). kind: artist | title | series."""
    __table_args__ = (UniqueConstraint("kind", "name_key"),)

    id: int | None = Field(default=None, primary_key=True)
    kind: str = Field(index=True)
    canonical: str = Field(index=True)
    name: str
    name_key: str  # normalized name for lookups
    source: str = ""  # AniList, MusicBrainz, iTunes, manual, ...
    created_at: datetime = Field(default_factory=utcnow)
