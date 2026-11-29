"""Name detection = title parser + (for anime) online lookup. Used by import and 'Re-detect names'."""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlmodel import Session

from music_organizer.config import Config
from music_organizer.db.models import Track
from music_organizer.metadata.anime import LookupUnavailable, anime_name, lookup_theme
from music_organizer.metadata.title_parser import ParseRules, parse_title
from music_organizer.services.edits import set_field
from music_organizer.services.library import preferred_source

NAME_FIELDS = ("title", "artist", "series", "category", "variant")


@dataclass
class Detection:
    values: dict[str, str]
    source: str = "YouTube title"
    confident: bool = False
    notes: list[str] = field(default_factory=list)


def rules_from(cfg: Config) -> ParseRules:
    return ParseRules.from_lines(cfg.noise_words, cfg.title_replacements)


def detect(raw_title: str, uploader: str, cfg: Config) -> Detection:
    p = parse_title(raw_title, uploader, rules_from(cfg))
    d = Detection(values={"title": p.title, "artist": p.artist, "series": p.series,
                          "category": p.category, "variant": p.variant}, confident=p.confident)
    if cfg.anime_lookup and p.category == "Anime" and p.series:
        try:
            theme = lookup_theme(p.series, p.theme_kind, p.theme_number, p.title if p.title_found else "",
                                 language=cfg.anime_name_language)
        except LookupUnavailable:
            theme = None
            d.notes.append("anime databases unreachable; try Re-detect later")
        if theme:
            d.values["series"] = theme.series
            if theme.song_title:
                d.values["title"] = theme.song_title
                d.values["artist"] = theme.artist or d.values["artist"]
                d.confident = True
            d.source = theme.provider
    elif cfg.anime_lookup and p.category == "Game" and p.series:
        # "Kill la Kill OST - Blumenkranz": soundtrack of an anime, not a game?
        name = anime_name(p.series, cfg.anime_name_language)
        if name:
            d.values.update(series=name, category="Anime")
            d.source = "AniList"
    return d


def redetect_track(session: Session, track: Track, cfg: Config) -> list[str]:
    """Re-run detection from the original YouTube title. Locked fields are kept; empty results never
    blank out a value. Returns the changed field names (song is flagged for review if anything changed)."""
    src = preferred_source(session, track)
    if src is None or not src.title:
        return []
    d = detect(src.title, src.uploader, cfg)
    changed = [f for f in NAME_FIELDS
               if d.values.get(f) and set_field(session, track, f, d.values[f], origin="re-detect")]
    if changed:
        track.needs_review, track.user_approved = True, False  # approval was for the old name
        track.name_source = d.source
        session.add(track)
    return changed
