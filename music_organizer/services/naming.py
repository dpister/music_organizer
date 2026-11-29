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

from dataclasses import dataclass, field

from sqlmodel import Session, select

from music_organizer.config import Config
from music_organizer.db.models import ChangeLog, Playlist, PlaylistEntry, Track
from music_organizer.metadata.anime import LookupUnavailable, anime_name, lookup_theme
from music_organizer.metadata.artists import finalize, join_artists, split_artists
from music_organizer.metadata.title_parser import ParseRules, parse_title
from music_organizer.services import aliases
from music_organizer.services.edits import set_field
from music_organizer.services.library import preferred_source

NAME_FIELDS = ("title", "artist", "series", "theme", "category", "variant")


@dataclass
class Detection:
    values: dict[str, str]
    source: str = "YouTube title"
    confident: bool = False
    category_strong: bool = False
    category_source: str = "guess"
    notes: list[str] = field(default_factory=list)
    # (kind, canonical, other names) learned from databases
    learned: list[tuple[str, str, list[str], str]] = field(default_factory=list)


def rules_from(cfg: Config) -> ParseRules:
    return ParseRules.from_lines(cfg.noise_words, cfg.title_replacements)


def detect(raw_title: str, uploader: str, cfg: Config, session: Session | None = None,
           default_category: str = "") -> Detection:
    p = parse_title(raw_title, uploader, rules_from(cfg))
    d = Detection(values={"title": p.title, "artist": p.artist, "series": p.series, "theme": p.theme,
                          "category": p.category, "variant": p.variant}, confident=p.confident,
                  category_strong=p.category == "Anime")
    if cfg.anime_lookup and p.category == "Anime" and p.series:
        try:
            theme = lookup_theme(p.series, p.theme_kind, p.theme_number, p.title if p.title_found else "",
                                 language=cfg.anime_name_language)
        except LookupUnavailable:
            theme = None
            d.notes.append("anime databases unreachable; try Re-detect later")
        if theme:
            d.values["series"] = theme.series
            d.learned.append(("series", theme.series, [p.series, *theme.series_aliases], theme.provider))
            if theme.kind:  # the database knows which opening/ending it is
                d.values["theme"] = f"{theme.kind}{theme.number or ''}"
            if theme.song_title:
                d.values["title"] = theme.song_title
                d.values["artist"] = theme.artist or d.values["artist"]
                d.confident = True
                d.learned.append(("title", theme.song_title, theme.title_aliases, theme.provider))
                if theme.artist and theme.artist_aliases:
                    d.learned.append(("artist", theme.artist, theme.artist_aliases, theme.provider))
            d.source = theme.provider
    elif cfg.anime_lookup and p.category == "Game" and p.series:
        # "Kill la Kill OST - Blumenkranz": soundtrack of an anime, not a game?
        found = anime_name(p.series, cfg.anime_name_language)
        if found:
            name, other_names = found
            d.values.update(series=name, category="Anime")
            d.category_strong = True
            d.source = "AniList"
            d.learned.append(("series", name, [p.series, *other_names], "AniList"))

    if d.category_strong:
        d.category_source = "detected"
    elif default_category:
        d.values["category"] = default_category  # "Music"/"Game" were only guesses
        d.category_source = "playlist"

    if session is not None:
        for kind, canon, names, source in d.learned:
            aliases.add(session, kind, canon, names, source)
        # Any known spelling -> the library's name ("Shingeki no Kyojin" == "Attack on Titan" == "進撃の巨人")
        if d.values["series"]:
            d.values["series"] = aliases.canonical(session, "series", d.values["series"]) or d.values["series"]
        d.values["artist"] = join_artists(aliases.canonical_artists(session, split_artists(d.values["artist"])))
    d.values["artist"], d.values["title"] = finalize(d.values["artist"], d.values["title"], d.values["variant"])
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
    src = preferred_source(session, track)
    if src is None or not src.title:
        return []
    owned = parser_owned_fields(session, track.id)
    if not owned:
        return []
    d = detect(src.title, src.uploader, cfg, session, playlist_default_category(session, track.id))
    changed = [f for f in NAME_FIELDS
               if f in owned and d.values.get(f) and set_field(session, track, f, d.values[f], origin="re-detect")]
    if "category" in owned and not track.is_locked("category"):
        track.category_source = d.category_source
        session.add(track)
    if changed:
        track.needs_review, track.user_approved = True, False  # approval was for the old name
        track.name_source = d.source
        session.add(track)
    return changed
