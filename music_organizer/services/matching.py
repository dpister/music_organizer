"""Database check + cover selection for tracks.

- check_track: search the music databases with the track's *current* name (so manual edits are used),
  record the result, and on a match: approve the name, fill empty fields, use the database cover.
- redetect_cover: database cover if the track is matched, else the YouTube thumbnail. Covers you
  uploaded yourself are never replaced.
"""
from __future__ import annotations

import re

from rapidfuzz import fuzz
from sqlmodel import Session, select

from music_organizer.config import Config, get_data_dir
from music_organizer.db.models import Track, utcnow
from music_organizer.metadata import musicdb
from music_organizer.metadata.covers import fetch_image, normalize_cover, save_cover, youtube_thumbnail_urls
from music_organizer.metadata.artists import finalize, join_artists, split_artists
from music_organizer.services import aliases
from music_organizer.services.edits import set_field
from music_organizer.metadata import fingerprint, http
from music_organizer.services.library import absolute_path, audio_file_for, file_exists, preferred_source
from music_organizer.sources.ytdlp import fetch_video_info

ANIME_SONG_SOURCES = ("AnimeThemes", "MyAnimeList", "Anime News Network")


def _search_queries(session: Session, track: Track) -> tuple[list[str], list[str], list[tuple]]:
    """All known spellings of the title and artists, and the (provider, title, artist) searches to run."""
    parts = split_artists(track.artist)
    title_names = aliases.names(session, "title", track.title)
    artist_names = [n for a in parts for n in aliases.names(session, "artist", a)]
    queries = [(prov, track.title, parts[0] if parts else "") for prov in musicdb.PROVIDERS]
    native_title = next((t for t in title_names if aliases.has_japanese(t)), "")
    native_artist = next((a for a in artist_names if aliases.has_japanese(a)), "")
    if native_title or native_artist:  # e.g. "全力☆Summer!" / "米津玄師": search the Japanese stores too
        q = (native_title or track.title, native_artist or (parts[0] if parts else ""))
        queries += [(prov, *q) for prov in musicdb.NATIVE_PROVIDERS]
    return title_names, artist_names, queries


def existing_spelling(session: Session, name: str, exclude_track_id: int | None = None) -> str:
    """'ADO' -> 'Ado' if a database-confirmed song already writes this artist 'Ado' (other capitalization):
    the first spelling in the library wins, so every song shows the artist the same way."""
    like = f"%{name}%"
    # Only spellings a database confirmed count (a typed guess elsewhere shouldn't spread).
    stmt = select(Track.artist).where(Track.artist.ilike(like), Track.db_status == "matched")
    if exclude_track_id is not None:  # the song being checked doesn't count (its own spelling may be a guess)
        stmt = stmt.where(Track.id != exclude_track_id)
    for row in session.exec(stmt.limit(50)):
        for part in split_artists(row):
            if part.lower() == name.lower() and part != name:
                return part
    return name


def _localized_artists(session: Session, track_parts: list[str], db_artists: list[str],
                       track_id: int | None = None) -> list[str]:
    """Database artist names, but in the library's spelling: a known alias becomes its canonical name
    ("REOL" -> "Reol" if the library already says "Reol"), a Japanese-script name becomes its Latin alias.
    Featured artists the database doesn't list (Deezer only gives the main artist) are kept."""
    def library_name(name: str) -> str:
        known = aliases.canonical(session, "artist", name)
        if known and (aliases.is_latin(known) or not aliases.is_latin(name)):
            return known
        if not aliases.is_latin(name):  # the track's own Latin spelling, if it's a known alias of this one
            same = {aliases.key(n) for n in aliases.names(session, "artist", name)}
            return next((p for p in track_parts if aliases.key(p) in same), name)
        return existing_spelling(session, name, track_id)

    if len(track_parts) == 1 and len(db_artists) == 1:  # one artist on both sides: it's the same one
        return [library_name(db_artists[0])]
    out: list[str] = []
    used: set[str] = set()
    for name in db_artists:
        lib = library_name(name)
        out.append(lib)
        used |= {aliases.key(lib), aliases.key(name)}
        for part in track_parts:  # fuzzy-same as one of ours ("MYTH&ROID" vs "MYTH & ROID")
            if fuzz.token_set_ratio(musicdb._norm(part), musicdb._norm(name)) >= 85:
                used.add(aliases.key(part))
    out += [p for p in track_parts if aliases.key(p) not in used
            and aliases.key(aliases.canonical(session, "artist", p) or p) not in used]
    # same artist under two spellings -> once
    final: list[str] = []
    for a in out:
        canon = aliases.key(aliases.canonical(session, "artist", a) or a)
        if canon not in {aliases.key(aliases.canonical(session, "artist", f) or f) for f in final}:
            final.append(a)
    return final


def _learn_aliases(session: Session, track: Track, c: musicdb.DbCandidate, parts: list[str]) -> None:
    """A confirmed match tells us other spellings: remember them (Latin name stays canonical)."""
    if aliases.key(c.title) != aliases.key(track.title) and musicdb.detect_variant(c.title) == "original":
        aliases.add(session, "title", track.title, [c.title], c.provider)
    for latin, native in zip(c.artists, c.native_artists):  # MusicBrainz: romanized + original script
        if aliases.key(latin) != aliases.key(native):
            aliases.add(session, "artist", aliases.canonical(session, "artist", latin) or latin, [native], c.provider)
    for name in c.artists:
        for part in parts:
            if aliases.key(name) == aliases.key(part):
                continue
            if fuzz.token_set_ratio(musicdb._norm(part), musicdb._norm(name)) >= 85 or (
                    len(c.artists) == 1 and len(parts) == 1):
                canon = part if aliases.is_latin(part) or not aliases.is_latin(name) else name
                aliases.add(session, "artist", aliases.canonical(session, "artist", canon) or canon,
                            [part, name], c.provider)


def clean_db_title(title: str) -> str:
    """'Gurenge -TV version-' / 'KISS OF DEATH (Produced by HYDE)' / 'Through My Blood <AM>' -> the song's name:
    version info, producer credits and store suffixes don't belong in the title."""
    return re.sub(r"\s*[(\[][^)\]]*(?:version|ver\.|size|produced|prod\.|remaster)[^)\]]*[)\]]"
                  r"|\s+-[^-]*version-?$|\s*<[^<>]*>", "", title, flags=re.IGNORECASE).strip() or title


def _description(session: Session, src, cfg: Config) -> str:
    """The video description (snapshot). Fetched once from YouTube if the import didn't have it."""
    if src.description or not src.alive or src.platform != "youtube":
        return src.description or ""
    try:
        info = fetch_video_info(src.url, cfg)
    except Exception:  # noqa: BLE001 - unavailable / limit reached: just no hints
        return ""
    src.description = (info or {}).get("description") or ""
    session.add(src)
    return src.description


def _fingerprint_match(session: Session, track: Track, cfg: Config, rejected: set[str]) -> musicdb.MatchResult | None:
    """Identify the downloaded file by its sound (AcoustID). None if not possible (no key, no fpcalc, no file)."""
    if not cfg.acoustid_api_key.strip():
        return None
    fpcalc = fingerprint.fpcalc_path(cfg.fpcalc_location)
    f = audio_file_for(session, track.id)
    if not fpcalc or not file_exists(cfg, f):
        return None
    try:
        if f.fingerprint and ":" in f.fingerprint:
            dur, fp = f.fingerprint.split(":", 1)
            duration = float(dur)
        else:
            duration, fp = fingerprint.fingerprint(absolute_path(cfg, f), fpcalc)
            f.fingerprint = f"{duration:.0f}:{fp}"
            session.add(f)
        matches = fingerprint.lookup(cfg.acoustid_api_key.strip(), duration, fp)
    except http.ProviderDown:
        return musicdb.MatchResult("error", note="Fingerprint skipped: AcoustID is paused after an error "
                                                 "or today's budget is used up")
    except Exception as e:  # noqa: BLE001 - the name searches still run, but say why
        return musicdb.MatchResult("error", note=f"Fingerprint failed: {str(e)[:150]}")
    if not matches:
        return musicdb.MatchResult("error", note="Fingerprint: AcoustID doesn't know this recording")
    for score, c in matches:
        if score < fingerprint.MIN_SCORE or c.id in rejected:
            continue
        c_variant = musicdb.detect_variant(c.title)
        if c_variant == track.variant:
            return musicdb.MatchResult("matched", c, f"identified by its sound (AcoustID, {score:.0%} sure)")
        # The audio IS that recording, but our variant label disagrees: let the user decide.
        label = musicdb.VARIANT_LABELS
        return musicdb.MatchResult("doubt", c, f"The audio matches the {label.get(c_variant, c_variant)} recording "
                                               f"in MusicBrainz, but this song is marked "
                                               f"{label.get(track.variant, track.variant)}: is the variant right?")
    best = max(score for score, _ in matches)
    return musicdb.MatchResult("error", note=f"Fingerprint: no confident match (best {best:.0%})")


def check_track(session: Session, track: Track, cfg: Config) -> str:
    """Returns the new db_status."""
    src = preferred_source(session, track)
    yt_duration = src.duration if src else None
    title_names, artist_names, queries = _search_queries(session, track)
    rejected = set(track.db_rejected or [])
    result: musicdb.MatchResult | None = None
    doubt: musicdb.MatchResult | None = None
    failures = attempts = 0
    via_text = False
    fp = _fingerprint_match(session, track, cfg, rejected)
    fp_note = fp.note if fp is not None and fp.status == "error" else ""
    if fp is not None:
        if fp.status == "matched":
            result, via_text = fp, True  # the audio itself identified the song: take the database's names
        elif fp.status == "doubt":
            doubt = fp
    for provider, q_title, q_artist in (queries if not (result and result.status == "matched") else []):
        attempts += 1
        try:
            candidates = provider(q_title, q_artist)
        except Exception:  # noqa: BLE001 - outage: try the next database
            failures += 1
            continue
        candidates = [c for c in candidates if c.id not in rejected]  # entries you marked as wrong
        r = musicdb.best_match(title_names, artist_names, track.variant, yt_duration, candidates)
        if r.status == "matched":
            result = r
            break
        if r.status == "doubt" and doubt is None:
            doubt = r
        elif r.status == "not_found" and result is None:
            result = r  # keep the most informative "not found" note

    if not (result and result.status == "matched") and src and src.title:
        # Fallback: search with the original YouTube title and accept only entries whose title AND artist
        # both appear in it. Works even when the title was parsed wrong (swapped title/artist, clutter).
        text = f"{src.title} {src.uploader}"
        queries = musicdb.free_text_queries(src.title)
        # MusicBrainz needs field searches, not free text. The first provider (Deezer, fast) tries every
        # reading; the others (iTunes allows ~20 searches a minute) only the best two.
        text_providers = [p for p in musicdb.PROVIDERS if p is not musicdb.musicbrainz_search]
        if aliases.has_japanese(src.title):
            text_providers += [p for p in musicdb.NATIVE_PROVIDERS if p is not musicdb.musicbrainz_search]
        plan = [(p, len(queries) if i == 0 else 2) for i, p in enumerate(text_providers)]
        seen: set[str] = set()
        for provider, n in plan:
            if result and result.status == "matched":
                break
            for q in queries[:n]:
                attempts += 1
                try:
                    candidates = [c for c in provider(q, "") if c.id not in rejected and c.id not in seen]
                except Exception:  # noqa: BLE001
                    failures += 1
                    break
                seen.update(c.id for c in candidates)
                r = musicdb.match_in_text(text, track.variant, yt_duration, candidates)
                if r.status == "matched":
                    result, via_text = r, True
                    break
                if r.status == "doubt" and doubt is None:
                    doubt = r

    if not (result and result.status == "matched") and src is not None and cfg.use_descriptions:
        for hint_title, hint_artist in musicdb.description_hints(_description(session, src, cfg)):
            hint_artists = split_artists(hint_artist)
            for provider in [p for p in musicdb.PROVIDERS][:2]:
                attempts += 1
                try:
                    candidates = [c for c in provider(hint_title, hint_artists[0] if hint_artists else "")
                                  if c.id not in rejected]
                except Exception:  # noqa: BLE001
                    failures += 1
                    continue
                r = musicdb.best_match([hint_title], hint_artists, track.variant, yt_duration, candidates)
                if r.status == "matched":
                    r.note = "found via the video description"
                    result, via_text = r, True
                    break
                if r.status == "doubt" and doubt is None:
                    doubt = r
            if result and result.status == "matched":
                break

    track.db_checked_at = utcnow()
    track.db_dirty = False
    if result and result.status == "matched":
        c = result.candidate
        parts = split_artists(track.artist)
        track.db_status, track.db_source, track.db_id, track.db_url = "matched", c.provider, c.id, c.url
        track.db_note = result.note
        track.db_cover_url = c.cover_url
        track.needs_review = False  # a database confirmed it: nothing to review
        if via_text:
            parts = []  # the parsed name was unreliable (that's why the normal search failed)
        else:
            _learn_aliases(session, track, c, parts)
        # Artist list from the database (romaji kept); locked fields are never touched.
        artist, _ = finalize(join_artists(_localized_artists(session, parts, c.artists, track.id)), track.title,
                             track.variant)
        if artist and artist != track.artist:
            set_field(session, track, "artist", artist, origin="database")
        # Title: an unlocked title is only a guess / search hint, so the database's title replaces it even when it is
        # spelled quite differently. Cleaned like everything else: version info and producer credits are dropped,
        # "feat. X" moves to the artists. Romaji first: a Latin title is not replaced by a Japanese-script one
        # (that one is remembered as an alternative name instead).
        db_featured, db_title = finalize("", clean_db_title(c.title), track.variant)
        if db_title and db_title != track.title and not track.is_locked("title"):
            if aliases.is_latin(db_title) or not aliases.is_latin(track.title):
                aliases.add(session, "title", db_title, [track.title], c.provider)
                set_field(session, track, "title", db_title, origin="database")
            else:
                aliases.add(session, "title", track.title, [db_title], c.provider)
        if db_featured:
            set_field(session, track, "artist", join_artists([*split_artists(track.artist),
                                                               *split_artists(db_featured)]), origin="database")
        if not track.year and c.year:
            set_field(session, track, "year", c.year, origin="database")
        if track.cover_source not in ("manual", "none") and c.cover_url:
            apply_cover(track, [c.cover_url], "database")
        track.db_dirty = False  # our own database fills don't count as "changed since the check"
        session.add(track)
        return track.db_status

    # Not matched: the song is only approved if you approved it yourself.
    track.needs_review = not track.user_approved
    if doubt:
        c = doubt.candidate
        track.db_status, track.db_source, track.db_id, track.db_url = "doubt", c.provider, c.id, c.url
        track.db_note, track.db_cover_url = doubt.note, ""
    elif track.name_source in ANIME_SONG_SOURCES and failures < attempts:
        # Song title + artist came from an anime theme database, but no music database has it.
        track.db_status, track.db_source, track.db_id, track.db_url = "matched", track.name_source, "", ""
        track.db_note = "Found in an anime theme database (length not verified: check the variant yourself)"
        track.needs_review = False
        if track.name_source in (track.db_rejected or []):
            track.db_status, track.db_source = "not_found", ""
            track.db_note = "You marked the anime database entry as wrong"
            track.needs_review = not track.user_approved
    elif attempts and failures == attempts:
        track.db_status, track.db_note = "unavailable", "Databases unreachable; check again later"
        track.db_dirty = True
    else:
        track.db_status, track.db_source, track.db_id, track.db_url, track.db_cover_url = "not_found", "", "", "", ""
        track.db_note = (result.note if result else "") or "no matching entry"
    if fp_note:  # say why the audio fingerprint didn't decide it
        track.db_note = f"{track.db_note} · {fp_note}" if track.db_note else fp_note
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
