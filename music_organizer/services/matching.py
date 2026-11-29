"""Database check + cover selection for tracks.

- check_track: search the music databases with the track's *current* name (so manual edits are used),
  record the result, and on a match: approve the name, fill empty fields, use the database cover.
- redetect_cover: database cover if the track is matched, else the YouTube thumbnail. Covers you
  uploaded yourself are never replaced.
"""
from __future__ import annotations

from sqlmodel import Session

from music_organizer.config import Config, get_data_dir
from music_organizer.db.models import Track, utcnow
from music_organizer.metadata import musicdb
from music_organizer.metadata.covers import fetch_image, normalize_cover, save_cover, youtube_thumbnail_urls
from music_organizer.services.edits import set_field
from music_organizer.services.library import preferred_source

ANIME_SONG_SOURCES = ("AnimeThemes", "MyAnimeList")


def check_track(session: Session, track: Track, cfg: Config) -> str:
    """Returns the new db_status."""
    src = preferred_source(session, track)
    yt_duration = src.duration if src else None
    result: musicdb.MatchResult | None = None
    doubt: musicdb.MatchResult | None = None
    failures = 0
    for provider in musicdb.PROVIDERS:
        try:
            candidates = provider(track.title, track.artist)
        except Exception:  # noqa: BLE001 - outage: try the next database
            failures += 1
            continue
        rejected = set(track.db_rejected or [])
        candidates = [c for c in candidates if c.id not in rejected]  # entries you marked as wrong
        r = musicdb.best_match(track.title, track.artist, track.variant, yt_duration, candidates)
        if r.status == "matched":
            result = r
            break
        if r.status == "doubt" and doubt is None:
            doubt = r
        elif r.status == "not_found" and result is None:
            result = r  # keep the most informative "not found" note

    track.db_checked_at = utcnow()
    track.db_dirty = False
    if result and result.status == "matched":
        c = result.candidate
        track.db_status, track.db_source, track.db_id, track.db_url = "matched", c.provider, c.id, c.url
        track.db_note = result.note
        track.db_cover_url = c.cover_url
        track.needs_review = False  # a database confirmed it: nothing to review
        # Fill gaps / fix capitalization. Locked (hand-edited) fields are never touched.
        if not track.artist and c.artist:
            set_field(session, track, "artist", c.artist, origin="database")
        if c.title and musicdb._norm(c.title) == musicdb._norm(track.title) and c.title != track.title:
            set_field(session, track, "title", c.title, origin="database")
        if not track.year and c.year:
            set_field(session, track, "year", c.year, origin="database")
        if track.cover_source not in ("manual", "none") and c.cover_url:
            apply_cover(track, [c.cover_url], "database")
        session.add(track)
        return track.db_status

    # Not matched: the song is only approved if you approved it yourself.
    track.needs_review = not track.user_approved
    if doubt:
        c = doubt.candidate
        track.db_status, track.db_source, track.db_id, track.db_url = "doubt", c.provider, c.id, c.url
        track.db_note, track.db_cover_url = doubt.note, ""
    elif track.name_source in ANIME_SONG_SOURCES and failures < len(musicdb.PROVIDERS):
        # Song title + artist came from an anime theme database, but no music database has it.
        track.db_status, track.db_source, track.db_id, track.db_url = "matched", track.name_source, "", ""
        track.db_note = "Found in an anime theme database (length not verified: check the variant yourself)"
        track.needs_review = False
        if track.name_source in (track.db_rejected or []):
            track.db_status, track.db_source = "not_found", ""
            track.db_note = "You marked the anime database entry as wrong"
            track.needs_review = not track.user_approved
    elif failures == len(musicdb.PROVIDERS):
        track.db_status, track.db_note = "unavailable", "Databases unreachable; check again later"
        track.db_dirty = True
    else:
        track.db_status, track.db_source, track.db_id, track.db_url, track.db_cover_url = "not_found", "", "", "", ""
        track.db_note = (result.note if result else "") or "no matching entry"
    session.add(track)
    return track.db_status


def apply_cover(track: Track, urls: list[str], source: str) -> bool:
    img = fetch_image(urls)
    if not img:
        return False
    try:
        jpeg = normalize_cover(img)
    except Exception:  # noqa: BLE001
        return False
    track.cover_path = save_cover(get_data_dir(), track.id, jpeg)
    track.cover_source = source
    track.updated_at = utcnow()
    return True


def redetect_cover(session: Session, track: Track, force: bool = False) -> str:
    """Returns what happened: kept | database | youtube | none.
    Without force, covers you uploaded (or 'no cover' you chose) are kept."""
    if track.cover_source in ("manual", "none") and not force:
        return "kept"
    result = "none"
    if track.db_status == "matched" and track.db_cover_url and apply_cover(track, [track.db_cover_url], "database"):
        result = "database"
    else:
        src = preferred_source(session, track)
        if src and src.platform == "youtube":
            urls = [*youtube_thumbnail_urls(src.external_id), src.thumbnail_url]
            if apply_cover(track, urls, "youtube"):
                result = "youtube"
        elif src and src.thumbnail_url and apply_cover(track, [src.thumbnail_url], "youtube"):
            result = "youtube"
    session.add(track)
    return result


# ---------------- manual decisions (pipeline menus) ----------------

def approve(track: Track) -> None:
    track.user_approved = True
    track.needs_review = False


def unapprove(track: Track) -> None:
    track.user_approved = False
    track.needs_review = True


def mark_not_found(session: Session, track: Track) -> None:
    """The found entry is wrong: forget it (and never match it again), back to Review."""
    wrong = track.db_id or (track.db_source if track.db_source in ANIME_SONG_SOURCES else "")
    if wrong:
        track.db_rejected = sorted({*(track.db_rejected or []), wrong})
    track.db_status, track.db_source, track.db_id, track.db_url, track.db_cover_url = "not_found", "", "", "", ""
    track.db_note = "Marked as not found by you"
    track.db_checked_at, track.db_dirty = utcnow(), False
    track.user_approved, track.needs_review = False, True
    if track.cover_source == "database":
        redetect_cover(session, track)  # the cover belonged to the wrong entry
    session.add(track)


def use_thumbnail(session: Session, track: Track) -> bool:
    src = preferred_source(session, track)
    if src is None:
        return False
    urls = [*youtube_thumbnail_urls(src.external_id), src.thumbnail_url] if src.platform == "youtube"         else [src.thumbnail_url]
    ok = apply_cover(track, urls, "youtube")
    session.add(track)
    return ok


def remove_cover(session: Session, track: Track) -> None:
    track.cover_path = None
    track.cover_source = "none"
    track.updated_at = utcnow()
    session.add(track)
