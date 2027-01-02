"""Database models.

Track  = the song itself (stable forever, what playlists point to)
Source = one source of a song (a YouTube video etc.); can die, can be replaced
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
    series_id: int | None = None  # AniList id of the anime's first season: one name per anime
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
    # Fields you locked (🔒): taken as absolutely true, automation never changes them.
    locked_fields: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    # What the hinted and locked fields would be without you (services/automatic.py). {}: none is.
    auto_values: dict | None = Field(default_factory=dict, sa_column=Column(JSON))
    # Fields you gave as a hint (💡): used to search with, but a database match may correct them (the corrected
    # value stays a hint). Every other field is automatic and is rebuilt from the video on each database check.
    # None = not migrated yet (db/session.py fills it once from the change history).
    hinted_fields: list[str] | None = Field(default=None, sa_column=Column(JSON))
    # Where the name came from: "YouTube title", "AnimeThemes", "MyAnimeList", "AniList", "manual", ...
    name_source: str = ""
    name_source_url: str = ""  # the entry's page there (anime databases), for the link "name found in ..."
    # Database check: "" (never checked) | matched | doubt (found, but length/variant disagrees)
    #                 | not_found | unavailable (databases unreachable)
    db_status: str = ""
    db_source: str = ""  # Deezer / MusicBrainz / AnimeThemes ...
    db_id: str = ""
    db_url: str = ""
    db_note: str = ""
    db_cover_url: str = ""
    db_checked_at: datetime | None = None
    db_dirty: bool = False  # something the last check relied on changed since: the Database state is "Search DB"
    # You edited a name (hint 💡 or lock 🔒) since the last check: the filter "Unsearched hints / locks".
    db_edited: bool = False
    # Something other than your hints and locks changed, so a song that was "Not in DB" might be found now: a download (the
    # audio can be listened to), another source, forgotten wrong entries, a new AcoustID key.
    db_stale: bool = False
    # {} = the last search was complete. Else the steps left open because a service didn't respond, and the services
    # asked (services/search_log.py): the state label "Incomplete" and the song page's "Search logs".
    incomplete: dict = Field(default_factory=dict, sa_column=Column(JSON))
    # Entries the user said are wrong ("Mark as not found"): never matched again.
    db_rejected: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    # What the entries above and the found entry are, in words ('Title · Artist · Album (2019) · 4:12'), by entry
    # id: shown on the song page. Kept at each search; read from the database once for older entries.
    db_previews: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON))
    # You said you are done searching ("Approve DB"). Says nothing about the names (data_approved does).
    user_approved: bool = False
    # How far the text data (title, artist, series, Info) can be trusted, judged at each database check:
    # "" (not judged) | confident (a match that fits the video) | conflict (see data_note) | unverified (no match)
    data_status: str = ""
    data_note: str = ""
    # The fields the last search didn't confirm, with the reason (services/verified.py). None: searched before this was kept.
    data_open: dict | None = Field(default=None, sa_column=Column(JSON))
    data_approved: bool = False  # you said the data is right ("Approve Data")
    # You said the audio file is enough, no video is needed ("Mark as local only"). Counts while the file is there.
    local_only: bool = False
    cover_source: str = ""  # database | youtube (thumbnail) | file (picture of an imported file) | manual | none (you chose No Cover)
    # A song imported from a file without a known video: what the file's tags said (title, artist, album, genre,
    # year, variant, duration). Stands in for the video: names go back to it (naming.detect_tags).
    file_tags: dict = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    def is_locked(self, field_name: str) -> bool:
        return field_name in (self.locked_fields or [])

    def is_hinted(self, field_name: str) -> bool:
        return not self.is_locked(field_name) and field_name in (self.hinted_fields or [])

    def mark(self, field_name: str) -> str:
        """'lock' | 'hint' | '' (automatic)."""
        return "lock" if self.is_locked(field_name) else "hint" if self.is_hinted(field_name) else ""

    @property
    def name_link(self) -> str:
        """The page of the entry the names came from; for a song found before the link was kept (or a source without
        pages), the anime's AniList page."""
        if self.name_source_url:
            return self.name_source_url
        if self.series_id and self.name_source not in ("", "YouTube title", "file tags", "manual"):
            return f"https://anilist.co/anime/{self.series_id}"
        return ""

    @property
    def data_conflict(self) -> bool:
        """The Data step is orange: a field isn't verified and you didn't approve the Data. Better a few more songs to
        approve than a wrong one that looks fine."""
        from music_organizer.services.verified import unverified  # noqa: PLC0415 - (it reads this model)
        return not self.data_approved and bool(unverified(self))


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
    alive: bool = True  # LibSync can use this source (False: gone, blocked here, members only)
    unavailable_reason: str = ""  # why it can't be used (or why it is 18+), with the Wayback Machine's notes
    # Why it can't be used, or 18+ (alive, needs cookies): "" | gone | blocked | members | age (sources/ytdlp.classify)
    video_state: str = ""
    rejected: bool = False  # you said "Mark wrong source": never suggest again
    rejected_at: datetime | None = None  # when: "Previous source" in the source window goes back to the last one
    # "Find another source" found it; not used until you (or a sound match) choose it
    suggested: bool = False
    # Stands in for a dead source: gives the audio and the playlist slot, the names stay the song's own video's
    replacement: bool = False
    # Where it came from: "" the import (a playlist), "search" (Find another source), "link" (Add source link).
    # Reset Song keeps only the imported ones.
    origin: str = ""
    sound_match: float | None = None  # fingerprint similarity to the song's file (1.0 = the same sound)
    sound_note: str = ""  # why its sound couldn't be compared (videos.compare_sound); tried again later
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
    gain: float = 0.0  # normalized: by how many dB it was made louder (services/normalize.py)
    gain_state: str = ""  # "": not looked at; "ok"; else why it can't be normalized
    created_at: datetime = Field(default_factory=utcnow)


class Playlist(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True)
    origin_url: str = ""  # YouTube playlist it was imported from, if any
    # Category for songs whose own category is only a guess (most playlists are one kind of music).
    default_category: str = ""
    checked_at: datetime | None = None  # last compared with the YouTube playlist (services/untracked.py)
    video_count: int | None = None  # how many videos it had then (None: its videos weren't kept yet)
    # YouTube says that the playlist doesn't exist (private or deleted: it doesn't tell which): an invalid link.
    gone: bool = False
    created_at: datetime = Field(default_factory=utcnow)

    @property
    def only_here(self) -> bool:
        """A local playlist: no link, or an invalid one. No YouTube playlist to compare with or to change."""
        return not self.origin_url or self.gone


class PlaylistEntry(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("playlist_id", "track_id"),)

    id: int | None = Field(default=None, primary_key=True)
    playlist_id: int = Field(foreign_key="playlist.id", index=True)
    track_id: int = Field(foreign_key="track.id", index=True)
    position: int = 0


class DuplicatePair(SQLModel, table=True):
    """What is known about two songs (a_id < b_id) that may be the same one (services/duplicates.py)."""
    __table_args__ = (UniqueConstraint("a_id", "b_id"),)

    id: int | None = Field(default=None, primary_key=True)
    a_id: int = Field(foreign_key="track.id", index=True)
    b_id: int = Field(foreign_key="track.id", index=True)
    sound: float | None = None  # how alike their files sound, if they sound the same (from 0.90 on)
    different: bool = False  # you said "Not a duplicate"


class Untracked(SQLModel, table=True):
    """What the last check found: every video of the YouTube playlists, and the audio files in the library folder
    that no song has. The Import page shows what the library doesn't have (services/untracked.listed)."""
    __table_args__ = (UniqueConstraint("kind", "key"),)

    id: int | None = Field(default=None, primary_key=True)
    kind: str  # video | file
    key: str = Field(index=True)  # the YouTube video id | the path relative to the library root
    title: str = ""
    artist: str = ""  # the channel | the file's artist tag
    duration: float | None = None
    playlist_ids: list[int] = Field(default_factory=list, sa_column=Column(JSON))  # video: the playlists it is in
    entry: dict = Field(default_factory=dict, sa_column=Column(JSON))  # video: the playlist entry, for the import
    dead: bool = False  # video: deleted or private
    link: str = ""  # file: the video its tags name ("youtube:<id>")
    also: list[str] | None = Field(default=None, sa_column=Column(JSON))  # file: the song's other videos (ids) in its tags
    stamp: str = ""  # file: size and time when its tags were read
    found_at: datetime = Field(default_factory=utcnow)


class Action(SQLModel, table=True):
    """One entry of a song's History: one action (a button, an edit, a search) and what it changed (its ChangeLog
    rows). Undo of it is an action too (undo_of): undoing that one is a redo (services/history.py)."""
    id: int | None = Field(default=None, primary_key=True)
    track_id: int = Field(foreign_key="track.id", index=True)
    key: str = ""  # an app.ACTIONS key (db_wrong, video_local...) or one of history.LABELS (edit, undo...)
    label: str = ""  # its name when it isn't the key's (Undo: ..., entries from before actions were kept)
    batch: str = ""  # the same for every song of one bulk action: "Undo for all" undoes them together
    origin: str = "you"  # you | auto (LibSync did it on its own: a search after an import, the format clean-up)
    undo_of: int | None = None  # the action this one undid
    undone_by: int | None = None  # the action that undid this one
    merged_into: int | None = None  # an entry of a merged song: the merge entry it is shown under (no Undo)
    created_at: datetime = Field(default_factory=utcnow)


class ChangeLog(SQLModel, table=True):
    """What one action changed in one part of the song (services/history.py: kind and key)."""
    id: int | None = Field(default=None, primary_key=True)
    track_id: int = Field(foreign_key="track.id", index=True)
    action_id: int | None = Field(default=None, index=True)
    # field (a name field: `field` is its name) | entry | rejected | approval | data_approval | cover | video | file
    # | source | playlist | youtube | state (bookkeeping, never blocks an Undo) | merge
    kind: str = "field"
    field: str  # the key of the part: "title", "entry", "source:12", "playlist:3", "youtube:3:<video id>"...
    old_value: str = ""  # in words, for the page (a name field: its value)
    new_value: str = ""
    old_data: dict | None = Field(default=None, sa_column=Column(JSON))  # what Undo puts back
    new_data: dict | None = Field(default=None, sa_column=Column(JSON))
    origin: str = "manual"  # a name field: what wrote it (manual | database | re-detect | playlist | cleanup | undo...)
    undone: bool = False  # (entries from before actions were kept)
    created_at: datetime = Field(default_factory=utcnow)


class Job(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    kind: str
    label: str = ""
    status: str = "queued"  # queued | running | done | failed | cancelled
    progress: int = 0
    total: int = 0
    message: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None
    dismissed: bool = False  # ✕ in the jobs panel: no longer shown
    task: str | None = None  # the name of its function, and the seconds one song took: for the time later jobs of the
    pace: float | None = None  # same task take (services/time_left.py)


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
    guess: bool = False  # the app concluded it (names that read alike, same words); no database lists the two together
    # Series only: the anime (AniList id of its first season) the group stands for, and the season this name is
    # the name of ('Noragami Aragoto' -> 2); None for the names of the whole anime.
    series_id: int | None = None
    season: int | None = None
    created_at: datetime = Field(default_factory=utcnow)


class AliasPair(SQLModel, table=True):
    """What is known about two names (their keys, a_key < b_key) that are not in one group:
    'different' = you said they are not the same (never joined automatically again);
    'maybe' = a database listed them together, but each already belongs to another group (Names page hint)."""
    __table_args__ = (UniqueConstraint("kind", "a_key", "b_key"),)

    id: int | None = Field(default=None, primary_key=True)
    kind: str = Field(index=True)
    a_key: str
    b_key: str
    verdict: str = "different"
    a_name: str = ""  # the names as written, for the Names page (a name you removed has no other record)
    b_name: str = ""

