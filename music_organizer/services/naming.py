"""Name detection = title parser + (in a search, for anime) online lookup.

Rules:
- Artists end up as a clean comma list (metadata/artists.finalize): featured artists from the title and a
  remix's remixer are added.
- Known alternative names (services/aliases) are turned into the library's canonical name, and every name
  an anime database reports is remembered.
- Category: a *strong* signal (OP/ED markers, an anime database hit) wins; otherwise it's only a guess and the
  playlist's default category (e.g. "Anime") is used instead.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from sqlmodel import Session, select

from music_organizer.config import Config
from music_organizer.db.models import ChangeLog, Playlist, PlaylistEntry, Track
from music_organizer.metadata.anime import (
    LookupUnavailable, anilist_url, clean_series_name, lookup_theme, season_from, season_of, series_display, series_info,
    theme_label, title_case,
)
from music_organizer.metadata.artists import finalize, join_artists, split_artists
from music_organizer.metadata import voices
from music_organizer.metadata.title_parser import ParseRules, parse_title
from music_organizer.services import aliases, automatic
from music_organizer.services.edits import IDENTITY_FIELDS, SEARCH_FIELDS, set_field
from music_organizer.services.library import names_source

NAME_FIELDS = ("title", "artist", "series", "theme", "category", "variant")


@dataclass
class Detection:
    values: dict[str, str]
    source: str = "YouTube title"
    source_url: str = ""  # the entry's page at the source (an anime database), when it has one
    confident: bool = False
    category_strong: bool = False
    category_source: str = "guess"
    notes: list[str] = field(default_factory=list)
    # (kind, canonical, other names, where from) learned from databases
    learned: list[tuple[str, str, list[str], str]] = field(default_factory=list)


def rules_from(cfg: Config) -> ParseRules:
    return ParseRules(cfg.noise_words)


def detect(raw_title: str, uploader: str, cfg: Config, session: Session | None = None,
           default_category: str = "", description: str = "", track_id: int | None = None,
           lookup: bool = False) -> Detection:
    """The names a video's title gives: cleaned up, in the library's spelling. lookup: also ask the anime databases
    (only a search does). track_id: the song this is for. Title names are learned only for a song (they are its own names)."""
    p = parse_title(raw_title, uploader, rules_from(cfg))
    # Series names are always clean ('OVERLORD III ED/' -> 'Overlord'); the season goes into Info ('Season 3 ED').
    base, video_season = season_of(clean_series_name(p.series))
    entry_season = asked_season = None
    tie = None  # (series name, AniList id, names of the season, season): the anime the series name is
    kind, number = p.theme_kind, p.theme_number
    d = Detection(values={"title": p.title, "artist": p.artist, "series": title_case(base), "theme": "",
                          "category": p.category, "variant": p.variant}, confident=p.confident,
                  category_strong=p.category == "Anime")
    lookup = lookup and cfg.anime_lookup
    if lookup and p.category == "Anime" and p.series:
        try:
            theme = lookup_theme(p.series, kind, number, p.title if p.title_found else "",
                                 language=cfg.anime_name_language, artist_hint=p.artist)
        except LookupUnavailable:
            theme = None
            d.notes.append("anime databases unreachable; try Re-detect later")
        if theme:
            d.values["series"] = theme.series
            if theme.song_title:  # the song's own anime entry
                entry_season = theme.season
            else:
                asked_season = theme.season
            tie = (theme.series, theme.series_id, theme.season_names, theme.season)
            d.learned.append(("series", theme.series, [p.series, *theme.series_aliases], theme.provider))
            if theme.kind:  # the database knows which opening/ending it is
                kind, number = theme.kind, theme.number
            if theme.song_title:
                from music_organizer.services.matching import clean_db_title  # noqa: PLC0415
                d.values["title"] = clean_db_title(theme.song_title)  # 'KISS OF DEATH (Produced by HYDE)'
                d.values["artist"] = theme.artist or d.values["artist"]
                d.confident = True
                d.learned.append(("title", theme.song_title, theme.title_aliases, theme.provider))
                if theme.artist and theme.artist_aliases:
                    d.learned.append(("artist", theme.artist, theme.artist_aliases, theme.provider))
            d.source, d.source_url = theme.provider, theme.url
    elif lookup and p.category == "Game" and p.series:
        # "Kill la Kill OST - Blumenkranz": soundtrack of an anime, not a game?
        info = series_info(p.series, cfg.anime_name_language)
        if info.anilist_id:
            d.values.update(series=info.name, category="Anime")
            asked_season = info.season
            tie = (info.name, info.anilist_id, info.season_names, info.season)
            d.category_strong = True
            d.source, d.source_url = "AniList", anilist_url(info.anilist_id)
            d.learned.append(("series", info.name, [p.series, *info.aliases], "AniList"))
    named_season = None
    if session is not None:
        for kind_, canon, names, source in d.learned:
            if kind_ == "title":
                if track_id is None:
                    continue
                kind_ = aliases.title_kind(track_id)
            aliases.add(session, kind_, canon, names, source)
        if tie is not None:
            aliases.tie_series(session, *tie)
        named_season = aliases.season_of_name(session, clean_series_name(p.series)) \
            or aliases.season_of_name(session, p.series)
    season = season_from(entry_season, video_season, named_season, asked_season)
    d.values["theme"] = theme_label(kind, number, season, p.is_ost)

    if d.category_strong:
        d.category_source = "detected"
    elif default_category:
        d.values["category"] = default_category  # "Music"/"Game" were only guesses
        d.category_source = "playlist"

    if session is not None:
        # Any known spelling -> the library's name ("Shingeki no Kyojin" == "Attack on Titan" == "進撃の巨人")
        if d.values["series"]:  # (season-free names: the season was taken out above)
            d.values["series"] = series_display(
                aliases.canonical(session, "series", d.values["series"], manual_only=d.source != "YouTube title")
                or d.values["series"])
        d.values["artist"] = join_artists(aliases.canonical_artists(session, split_artists(d.values["artist"])))
    d.values["artist"], d.values["title"] = finalize(d.values["artist"], d.values["title"], d.values["variant"])
    credit = voices.credit(split_artists(d.values["artist"]))  # '重音テトSV' -> 'Kasane Teto'
    if credit and all(voices.is_voice(a) for a in credit) and uploader:
        # only a voice credited: the channel is the producer if the video names it as its own (not a re-upload);
        # the database check asks VocaDB (matching.voice_producers)
        from music_organizer.services.matching import channel_as_producer  # noqa: PLC0415
        producer = channel_as_producer(uploader, raw_title, description)
        if producer:
            credit = voices.credit([producer, *credit])
    d.values["artist"] = join_artists(credit)
    return d


CATEGORY_GUESS_SOURCES = ("", "guess", "playlist")


def category_is_guess(session: Session, track: Track) -> bool:
    """True if nobody really decided this song's category: not you (edited/locked) and no real signal."""
    if track.is_locked("category") or track.category_source not in CATEGORY_GUESS_SOURCES:
        return False
    last = session.exec(select(ChangeLog.origin).where(ChangeLog.track_id == track.id, ChangeLog.field == "category")
                        .order_by(ChangeLog.id.desc())).first()
    return last not in ("manual", "undo")


def apply_playlist_category(session: Session, playlist: Playlist) -> list[Track]:
    """Set the playlist's default category on every song in it whose category is only a guess."""
    from music_organizer.services.library import playlist_tracks  # noqa: PLC0415
    changed = []
    if not playlist.default_category:
        return changed
    from music_organizer.services import history  # noqa: PLC0415
    batch = history.new_batch()
    for _entry, track in playlist_tracks(session, playlist.id):
        if category_is_guess(session, track):
            with history.action(session, track, "playlist_category", batch=batch, merge_within=60):
                if set_field(session, track, "category", playlist.default_category, origin="playlist"):
                    changed.append(track)
                track.category_source = "playlist"
                session.add(track)
    return changed


def playlist_default_category(session: Session, track_id: int) -> str:
    row = session.exec(
        select(Playlist.default_category).join(PlaylistEntry, PlaylistEntry.playlist_id == Playlist.id)
        .where(PlaylistEntry.track_id == track_id, Playlist.default_category != "")
    ).first()
    return row or ""


def detect_tags(tags: dict, cfg: Config, session: Session | None = None, default_category: str = "",
                track_id: int | None = None, lookup: bool = False) -> Detection:
    """The names of a song imported from a file without a known video (Track.file_tags). The title is read like a
    video title (a file name is one); the artist tag counts when the title names no artist, the album and the
    category (genre) tag when the title names none."""
    d = detect(tags.get("title") or "", "", cfg, session, default_category, track_id=track_id, lookup=lookup)
    d.source = "file tags" if d.source == "YouTube title" else d.source
    values = d.values
    if not values["artist"] and tags.get("artist"):
        names = split_artists(tags["artist"])
        if session is not None:
            names = aliases.canonical_artists(session, names)
        values["artist"], values["title"] = finalize(join_artists(names), values["title"], values["variant"])
    genre = next((c for c in cfg.categories if c.lower() == (tags.get("genre") or "").strip().lower()), "")
    if genre and genre != "Music":
        values["category"], d.category_source = genre, "detected"
    album = (tags.get("album") or "").strip()
    if not values["series"] and album and album.casefold() != (tags.get("title") or "").casefold():
        values["series"] = album
    if tags.get("variant"):  # written by LibSync
        values["variant"] = tags["variant"]
    return d


def video_detection(session: Session, track: Track, cfg: Config, lookup: bool = False) -> Detection | None:
    """The names this song's video gives today (None without a video title and file tags)."""
    src = names_source(session, track)  # the song's own video
    if src is None or not src.title or (src.replacement and track.file_tags):  # (a song from a file: a merged video stands in)
        if track.file_tags:
            return detect_tags(track.file_tags, cfg, session, playlist_default_category(session, track.id), track.id,
                               lookup)
        return None
    return detect(src.title, src.uploader, cfg, session, playlist_default_category(session, track.id),
                  src.description or "", track.id, lookup)


def free_fields(track: Track) -> list[str]:
    """Name fields the algorithm owns: not locked (🔒), not a hint (💡)."""
    return [f for f in NAME_FIELDS if not track.is_locked(f) and not track.is_hinted(f)]


def start_from_video(session: Session, track: Track, cfg: Config, lookup: bool = False) -> dict[str, str]:
    """Every field the algorithm wrote is put back to what the video says; hints and locked fields stay. lookup: a
    search starts here, so the anime databases are asked too; without it nothing is asked online. The History gets the
    net change of the whole action (services/history.action). Returns the values before, to compare."""
    before = {f: getattr(track, f) for f in NAME_FIELDS}
    before["_name_source"], before["_category_source"] = track.name_source, track.category_source
    before["_name_source_url"] = track.name_source_url
    d = video_detection(session, track, cfg, lookup)
    if d is None:
        return before
    free = free_fields(track)
    for f in free:
        value = d.values.get(f, "")
        if value or f != "title":  # a video that names no artist gives none (not the last check's credit)
            setattr(track, f, value)
    if "category" in free:
        track.category_source = d.category_source
    if "title" in free or "artist" in free:
        track.name_source, track.name_source_url = d.source, d.source_url
    automatic.start(track, d.values, {"name_source": d.source, "name_source_url": d.source_url,
                                      "category_source": d.category_source}, searched=lookup)
    session.add(track)
    return before


def reset_field(session: Session, track: Track, field: str, cfg: Config) -> bool:
    """🗑: forget your hint / lock; the field gets its automatic value back (services/automatic.py): the last search's,
    else what the video says. Nothing is asked online. A field that isn't yours is automatic already."""
    if not track.mark(field):
        return False
    auto = dict(track.auto_values or {})
    if field not in auto:  # hinted or locked before the automatic values were kept
        d = video_detection(session, track, cfg)
        if d is not None:
            auto |= {field: d.values.get(field, ""), "name_source": d.source, "name_source_url": d.source_url,
                     "category_source": d.category_source}
        elif field == "year":
            auto[field] = ""
    undone = _edit_undone(track, field)
    track.locked_fields = [f for f in (track.locked_fields or []) if f != field]
    track.hinted_fields = [f for f in (track.hinted_fields or []) if f != field]
    automatic.forget(track, field)
    session.add(track)
    value = auto.get(field)
    if value is None or field == "title" and not value:
        return False
    if field == "category":
        track.category_source = auto.get("category_source", "")
    if track.name_source == "manual" and not track.mark("title") and not track.mark("artist"):  # neither is yours now
        track.name_source, track.name_source_url = auto.get("name_source", ""), auto.get("name_source_url", "")
    changed = set_field(session, track, field, _library_spelling(session, field, value), origin="reset")
    if field == "year" and "year" in (track.data_open or {}):  # (it was about yours)
        track.data_open = {f: why for f, why in track.data_open.items() if f != "year"}
    if undone:
        left = automatic.names(track, "edited")
        track.db_edited = any(f in SEARCH_FIELDS for f in left)
        track.db_dirty = bool(auto.get("dirty")) or track.db_stale or any(f in IDENTITY_FIELDS for f in left)
    return changed


def _edit_undone(track: Track, field: str) -> bool:
    """Does the last search still hold when this field gets its automatic value back? It was made without your hint or
    lock, or the value is the found entry's."""
    if "edited" not in (track.auto_values or {}) and field not in automatic.names(track, "searched"):
        return False  # (hinted or locked before that was kept)
    if field not in automatic.names(track, "searched"):
        return True
    return field != "variant" and track.db_status == "matched" and bool(track.db_id)


def _library_spelling(session: Session, field: str, value: str) -> str:
    """The Names page may have given a name another library name since."""
    if field == "artist":
        return join_artists(aliases.canonical_artists(session, split_artists(value)))
    if field == "series":
        return aliases.canonical(session, "series", value, manual_only=True) or value
    return value
