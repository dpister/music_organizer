"""Name detection = title parser + (for anime) online lookup. Used by import and 'Re-detect names'.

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
    LookupUnavailable, anilist_url, clean_series_name, lookup_theme, season_from, season_of, series_info, theme_label, title_case,
)
from music_organizer.metadata.artists import finalize, join_artists, split_artists
from music_organizer.metadata import voices
from music_organizer.metadata.title_parser import ParseRules, parse_title
from music_organizer.services import aliases
from music_organizer.services.edits import set_field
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
    # (kind, canonical, other names) learned from databases
    learned: list[tuple[str, str, list[str], str]] = field(default_factory=list)


def rules_from(cfg: Config) -> ParseRules:
    return ParseRules(cfg.noise_words)


def detect(raw_title: str, uploader: str, cfg: Config, session: Session | None = None,
           default_category: str = "", description: str = "", track_id: int | None = None) -> Detection:
    """track_id: the song this is for. Title names are learned only for a song (they are its own names)."""
    p = parse_title(raw_title, uploader, rules_from(cfg))
    # Series names are always clean ('OVERLORD III ED/' -> 'Overlord'); the season goes into Info ('Season 3 ED').
    base, video_season = season_of(clean_series_name(p.series))
    entry_season = asked_season = None
    tie = None  # (series name, AniList id, names of the season, season): the anime the series name is
    kind, number = p.theme_kind, p.theme_number
    d = Detection(values={"title": p.title, "artist": p.artist, "series": title_case(base), "theme": "",
                          "category": p.category, "variant": p.variant}, confident=p.confident,
                  category_strong=p.category == "Anime")
    if cfg.anime_lookup and p.category == "Anime" and p.series:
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
    elif cfg.anime_lookup and p.category == "Game" and p.series:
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


def series_display(name: str) -> str:
    """How a series name is shown: clean, without a season, every word capitalized."""
    base, _season = season_of(clean_series_name(name))
    return title_case(base) if base else ""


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
    for _entry, track in playlist_tracks(session, playlist.id):
        if category_is_guess(session, track):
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


PARSER_ORIGINS = ("import", "re-detect")


def parser_owned_fields(session: Session, track_id: int) -> set[str]:
    """Fields whose current value came from the parser (set at import, never changed since, or last changed by
    an earlier parser run). Everything else - your guesses, database names, cleanups - is left alone."""
    last: dict[str, str] = {}
    for field_name, origin in session.exec(select(ChangeLog.field, ChangeLog.origin)
                                           .where(ChangeLog.track_id == track_id).order_by(ChangeLog.id)):
        last[field_name] = origin
    return {f for f in NAME_FIELDS if last.get(f, "import") in PARSER_ORIGINS}


def redetect_track(session: Session, track: Track, cfg: Config) -> list[str]:
    """Re-run the parser (and anime lookups) on the original YouTube title, so songs always reflect the current
    parser rules. Only refreshes fields the parser itself produced (see parser_owned_fields); locked fields and
    empty results never change anything. Returns the changed field names."""
    src = names_source(session, track)  # the song's own video
    if src is None or not src.title:
        return []
    owned = parser_owned_fields(session, track.id)
    if not owned:
        return []
    d = detect(src.title, src.uploader, cfg, session, playlist_default_category(session, track.id), src.description or "",
               track.id)
    changed = [f for f in NAME_FIELDS
               if f in owned and d.values.get(f) and set_field(session, track, f, d.values[f], origin="re-detect")]
    if "category" in owned and not track.is_locked("category"):
        track.category_source = d.category_source
        session.add(track)
    if set(changed) & {"title", "artist", "variant"}:
        track.needs_review, track.user_approved = True, False  # approval was for the old name
    if changed:
        track.name_source, track.name_source_url = d.source, d.source_url
        session.add(track)
    return changed


def detect_tags(tags: dict, cfg: Config, session: Session | None = None, default_category: str = "",
                track_id: int | None = None) -> Detection:
    """The names of a song imported from a file without a known video (Track.file_tags). The title is read like a
    video title (a file name is one); the artist tag counts when the title names no artist, the album and the
    category (genre) tag when the title names none."""
    d = detect(tags.get("title") or "", "", cfg, session, default_category, track_id=track_id)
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


def video_detection(session: Session, track: Track, cfg: Config) -> Detection | None:
    """What an import of this song's video would give today (None without a video title and file tags)."""
    src = names_source(session, track)  # the song's own video
    if src is None or not src.title:
        if track.file_tags:
            return detect_tags(track.file_tags, cfg, session, playlist_default_category(session, track.id), track.id)
        return None
    return detect(src.title, src.uploader, cfg, session, playlist_default_category(session, track.id),
                  src.description or "", track.id)


def free_fields(track: Track) -> list[str]:
    """Name fields the algorithm owns: not locked (🔒), not a hint (💡)."""
    return [f for f in NAME_FIELDS if not track.is_locked(f) and not track.is_hinted(f)]


def start_from_video(session: Session, track: Track, cfg: Config, force: bool = False) -> dict[str, str]:
    """A database check starts from the song's original state. Every field the algorithm wrote is put
    back to what the video says (as on import); hints and locked fields stay. Nothing is logged: the caller logs
    the net change after the check (see log_net_changes). Returns the values before, to restore or compare."""
    before = {f: getattr(track, f) for f in NAME_FIELDS}
    before["_name_source"], before["_category_source"] = track.name_source, track.category_source
    before["_name_source_url"] = track.name_source_url
    if track.user_approved and not force:
        return before  # you approved the names as they are
    d = video_detection(session, track, cfg)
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
    session.add(track)
    return before


def restore(track: Track, before: dict[str, str]) -> None:
    for f in NAME_FIELDS:
        setattr(track, f, before[f])
    track.name_source, track.category_source = before["_name_source"], before["_category_source"]
    track.name_source_url = before.get("_name_source_url", "")


def log_net_changes(session: Session, track: Track, before: dict[str, str], first_log_id: int) -> list[str]:
    """Replace the step-by-step log entries of one check (reset to the video, then database names) by one entry per
    field that really changed, so the history and undo stay readable. Returns the changed fields."""
    session.flush()
    rows = list(session.exec(select(ChangeLog).where(ChangeLog.track_id == track.id, ChangeLog.id > first_log_id,
                                                     ChangeLog.field.in_(NAME_FIELDS))))
    origins = {r.field: r.origin for r in rows}
    for r in rows:
        session.delete(r)
    changed = []
    for f in NAME_FIELDS:
        if getattr(track, f) != before[f]:
            changed.append(f)
            session.add(ChangeLog(track_id=track.id, field=f, old_value=before[f], new_value=getattr(track, f),
                                  origin=origins.get(f, "re-detect")))
    return changed


def last_log_id(session: Session) -> int:
    session.flush()
    return session.exec(select(ChangeLog.id).order_by(ChangeLog.id.desc())).first() or 0


def reset_field(session: Session, track: Track, field: str, cfg: Config) -> bool:
    """🗑: forget your hint / lock and put the field back to what an import of the video gives."""
    track.locked_fields = [f for f in (track.locked_fields or []) if f != field]
    track.hinted_fields = [f for f in (track.hinted_fields or []) if f != field]
    session.add(track)
    d = video_detection(session, track, cfg)
    if d is None:
        return False
    value = d.values.get(field, "")
    if field == "category":
        track.category_source = d.category_source
    if field == "title" and not value:
        return False
    return set_field(session, track, field, value, origin="reset")


def tidy_series_aliases(session: Session) -> int:
    """The alternative names, tidied (never a song). Series names point to clean canonical names
    ('OVERLORD III ED/' -> 'Overlord'); names saved before a rule existed are fixed once (`aliases.tidy`).
    Returns how many were changed."""
    from music_organizer.db.models import Alias  # noqa: PLC0415
    changed = 0
    for a in session.exec(select(Alias).where(Alias.kind == "series")):
        clean = series_display(a.canonical)
        if clean and clean != a.canonical:
            a.canonical = clean
            session.add(a)
            changed += 1
    # Artist groups named after a badly parsed piece ('(Attack on Titan anime theme) - 進撃の巨人 YOSHIKI'): the
    # group is forgotten (not your own names), so the real name is learned again
    from music_organizer.services.aliases import junk_artist_name, same_artist_name  # noqa: PLC0415
    for a in session.exec(select(Alias).where(Alias.kind == "artist", Alias.source != "manual")):
        if junk_artist_name(a.canonical):
            session.delete(a)
            changed += 1
        elif not same_artist_name(a.name, a.canonical):  # 'deadman 死人' filed under 'Noah Ryan Murphy'
            session.delete(a)
            changed += 1
    session.flush()
    return changed + aliases.tidy(session)  # credits of several artists, two groups for one name
