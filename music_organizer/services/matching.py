"""Database check + cover selection for tracks.

- check_track: search the music databases with the track's *current* name (so manual edits are used),
  record the result, and on a match: approve the name, fill empty fields, use the database cover.
- redetect_cover: database cover if the track is matched, else the YouTube thumbnail. Covers you
  uploaded yourself are never replaced.
"""
from __future__ import annotations

import re

from rapidfuzz import fuzz
from sqlalchemy import event, inspect
from sqlalchemy.orm import Session as OrmSession
from sqlmodel import Session, select

from music_organizer.config import Config, get_data_dir, load_config
from music_organizer.db.models import Source, Track, utcnow
from music_organizer.metadata import musicdb
from music_organizer.metadata.covers import cover_origin, fetch_image, kept_cover, normalize_cover, save_cover, saved_thumbnail, source_thumbnails
from music_organizer.metadata.artists import core_tokens, finalize, join_artists, merge_ampersand_groups, split_artists
from music_organizer.services import aliases, anime_info, automatic, replay, search_log, verified
from music_organizer.services.edits import set_field
from music_organizer.metadata import fingerprint, http, romaji, vocadb, voices
from music_organizer.metadata.anime import clean_series_name
from music_organizer.metadata.title_parser import ParseRules, edit_kind, parse_title, without_edit_kind
from music_organizer.services.library import (
    absolute_path,
    audio_file_for,
    file_exists,
    names_source,
    preferred_source,
)
from music_organizer.sources.ytdlp import classify_error, fetch_video_info

ANIME_SONG_SOURCES = ("AnimeThemes", "MyAnimeList", "Anime News Network")


def _parse_video(title: str, uploader: str = ""):
    """The video title read the way an import reads it: without your own words to remove from titles (Settings),
    so "what the video says" is the same for the names and for the checks that judge them."""
    return parse_title(title, uploader, ParseRules(load_config().noise_words))


def _search_queries(session: Session, track: Track) -> tuple[list[str], list[str], list[tuple]]:
    """All known spellings of the title and artists, and the (provider, title, artist) searches to run."""
    parts = split_artists(track.artist)
    # An edit is searched by the name of the song it was made from: 'Song (No Opera Edit)' -> 'Song'
    title = without_edit_kind(track.title) if track.variant == "edit" else track.title
    title_names = list(dict.fromkeys([*aliases.names(session, aliases.title_kind(track), title),
                                      *aliases.names(session, aliases.title_kind(track), track.title)]))
    artist_names = [n for a in parts for n in aliases.names(session, "artist", a)]
    queries = [(prov, title, parts[0] if parts else "") for prov in musicdb.PROVIDERS]
    native_title = next((t for t in title_names if aliases.has_japanese(t)), "")
    native_artist = next((a for a in artist_names if aliases.has_japanese(a)), "")
    if native_title or native_artist:  # e.g. "全力☆Summer!" / "米津玄師": search the Japanese stores too
        q = (native_title or title, native_artist or (parts[0] if parts else ""))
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


def _artist_index(session: Session, exclude_track_id: int | None) -> dict[frozenset[str], list[tuple[int, str]]]:
    """The plainly written artist names of every song ('Hiroyuki Sawano', never a joined or tagged one), by their
    words (core_tokens), in the songs' order: [(song id, name)]. Built once per session (a check asks for it several
    times, and a replay unit runs a song several times): with thousands of songs, reading every artist each time took
    100 ms a call. Built again when another song's artist changed in the session."""
    session._autoflush()  # (as a query would: what the session changed counts)
    changed = session.info.get("artist_changed", set()) - {exclude_track_id}
    index = session.info.get("artist_index")
    if index is None or changed:
        index = {}
        for track_id, artist in session.exec(select(Track.id, Track.artist).where(Track.artist != "")):
            for part in split_artists(artist):
                key = core_tokens(part)
                if key and " " in part and not re.search(r"[\[\]]", part):
                    index.setdefault(key, []).append((track_id, part))
        session.info["artist_index"], session.info["artist_changed"] = index, set()
    return index


@event.listens_for(OrmSession, "before_flush")
def _artists_changing(session, _ctx, _instances) -> None:
    """A song's artist is about to change: the session's artist index (`_artist_index`) may need building again."""
    if "artist_index" not in session.info:
        return
    for obj in (*session.new, *session.deleted, *session.dirty):
        if isinstance(obj, Track) and (obj in session.new or obj in session.deleted
                                       or inspect(obj).attrs.artist.history.has_changes()):
            session.info.setdefault("artist_changed", set()).add(obj.id)


def library_artist(session: Session, name: str, exclude_track_id: int | None = None) -> str:
    """Another spelling of the same person already in the library: same name words in any order, joined or with a
    project tag ('SawanoHiroyuki[nZk]' -> 'Hiroyuki Sawano'). The most used spelling wins; '' if none.
    What is found is remembered as an alternative name (a guess: the Names page shows it, and you can take the
    name out there, after which it is not found again)."""
    want = core_tokens(name)
    if not want:
        return ""
    counts: dict[str, int] = {}
    for track_id, part in _artist_index(session, exclude_track_id).get(want, ()):
        if track_id != exclude_track_id and part != name:
            counts[part] = counts.get(part, 0) + 1
    if not counts:  # no song writes it plainly yet: a known alternative name that does
        from music_organizer.db.models import Alias  # noqa: PLC0415
        for n in session.exec(select(Alias.name).where(Alias.kind == "artist")):
            if n != name and core_tokens(n) == want and " " in n and not re.search(r"[\[\]]", n) \
                    and aliases.is_latin(n):
                counts[n] = counts.get(n, 0) + 1
    mine = [aliases.key(name)]
    counts = {p: n for p, n in counts.items() if not aliases.different(session, "artist", mine, [aliases.key(p)])}
    best = max(counts, key=lambda p: counts[p], default="")
    if best:
        aliases.join(session, "artist", best, name, "library", guess=True)
    return best


def _same_person_names(session: Session, track: Track) -> None:
    """Every artist of the song in the library's plain spelling ('SawanoHiroyuki[nZk]' / 'SawanoHiroyuki' ->
    'Hiroyuki Sawano'), whichever step wrote it. Your Names page choices and locked fields stay."""
    if track.is_locked("artist") or track.is_hinted("artist"):
        return
    parts = split_artists(track.artist)
    new = [p if aliases.canonical(session, "artist", p, manual_only=True)
           else (library_artist(session, p, track.id) or p) for p in parts]
    if new != parts:
        set_field(session, track, "artist", join_artists(new), origin="database")


def _localized_artists(session: Session, track_parts: list[str], db_artists: list[str],
                       track_id: int | None = None) -> list[str]:
    """Database artist names, but in the library's spelling: a known alias becomes its canonical name
    ("REOL" -> "Reol" if the library already says "Reol"), a Japanese-script name becomes its Latin alias.
    Featured artists the database doesn't list (Deezer only gives the main artist) are kept."""
    def library_name(name: str) -> str:
        known = aliases.canonical(session, "artist", name)
        if known and not aliases.same_artist_name(name, known) \
                and not aliases.canonical(session, "artist", name, manual_only=True):
            known = None  # 'deadman 死人' is never 'Noah Ryan Murphy'
        if known and (aliases.is_latin(known) or not aliases.is_latin(name)):
            if aliases.canonical(session, "artist", known, manual_only=True):
                return known  # your choice on the Names page
            return library_artist(session, known, track_id) or known  # '澤野弘之' -> 'SawanoHiroyuki' -> 'Hiroyuki Sawano'
        if not aliases.is_latin(name):  # the track's own Latin spelling, if it's a known alias of this one
            same = {aliases.key(n) for n in aliases.names(session, "artist", name)}
            return next((p for p in track_parts if aliases.key(p) in same), name)
        same_person = library_artist(session, name, track_id)  # 'SawanoHiroyuki[nZk]' -> 'Hiroyuki Sawano'
        if same_person:
            return same_person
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
            if fuzz.token_set_ratio(musicdb._norm(part), musicdb._norm(name)) >= 85 \
                    or (len(aliases.key(name)) >= 4 and aliases.key(name) in aliases.key(part)):
                # (or a badly parsed piece around the name: '(Attack on Titan anime theme) - 進撃の巨人 YOSHIKI')
                used.add(aliases.key(part))
    out += [p for p in track_parts if aliases.key(p) not in used
            and aliases.key(aliases.canonical(session, "artist", p) or p) not in used]
    # same artist under two spellings -> once
    final: list[str] = []
    for a in out:
        canon = aliases.key(aliases.canonical(session, "artist", a) or a)
        if canon not in {aliases.key(aliases.canonical(session, "artist", f) or f) for f in final}:
            final.append(a)
    # the same person written another way ('SawanoHiroyuki[nZk]' -> 'Hiroyuki Sawano'), unless it's your choice
    final = [p for a in final for p in split_artists(a)]  # 'SawanoHiroyuki[nZk]: Tielle & Gemie' is two names
    return [a if aliases.canonical(session, "artist", a, manual_only=True)
            else (library_artist(session, a, track_id) or a) for a in final]


def _learn_aliases(session: Session, track: Track, c: musicdb.DbCandidate, parts: list[str]) -> None:
    """A confirmed match tells us other spellings: remember them (Latin name stays canonical)."""
    if aliases.key(c.title) != aliases.key(track.title) and musicdb.detect_variant(c.title) == "original":
        aliases.add(session, aliases.title_kind(track), track.title, [c.title], c.provider, guess=True)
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
                            [part, name], c.provider, guess=True)


def clean_db_title(title: str) -> str:
    """'Gurenge -TV version-' / 'KISS OF DEATH (Produced by HYDE)' / 'Through My Blood <AM>' -> the song's name:
    version info, producer credits and store suffixes don't belong in the title."""
    return re.sub(r"\s*[(\[][^)\]]*(?:version|ver\.|size|produced|prod\.|remaster|recording|re-?recorded)[^)\]]*[)\]]"
                  r"|\s+-[^-]*version-?$|\s*<[^<>]*>", "", title, flags=re.IGNORECASE).strip() or title


def _description(session: Session, src, cfg: Config) -> str:
    """The video description (snapshot). Fetched once from YouTube if the import didn't have it."""
    if src.description or not src.alive or src.platform != "youtube":
        return src.description or ""
    try:
        info = replay.online(("video info", src.url), lambda: fetch_video_info(src.url, cfg))
    except Exception as e:  # noqa: BLE001 - unavailable / limit reached: just no hints
        if not classify_error(str(e))[0]:  # not an answer about the video
            http.note_outage("youtube", e if http.is_outage(e) else ConnectionError(str(e)))
        return ""
    http.note_answer("youtube")
    src.description = (info or {}).get("description") or ""
    session.add(src)
    return src.description


def _reference_names(session: Session, track: Track, src) -> tuple[list[str], list[str], str]:
    """What the video itself says the song is: (titles, artists, text), to judge an audio fingerprint by.
    The song's current names count only if you typed or locked them: names from an earlier database match may
    come from a wrong recording (a cover filed under the same fingerprint) and would only confirm themselves."""
    text = f"{src.title} {src.uploader}" if src is not None else ""
    titles, artists = [], []
    if src is not None and src.title:
        p = _parse_video(src.title)
        if p.title_found:  # 'Highschool DxD Opening 1 Full' names no song: only a placeholder title
            titles.append(p.title)
        artists += split_artists(p.artist)
    own = track.name_source == "manual"
    if own or track.is_locked("title") or track.is_hinted("title"):
        titles += aliases.names(session, aliases.title_kind(track), track.title)
    if own or track.is_locked("artist") or track.is_hinted("artist"):
        artists += [n for a in split_artists(track.artist) for n in aliases.names(session, "artist", a)]
    return [t for t in titles if t], [a for a in artists if a], text


def _base_title(title: str) -> str:
    return re.sub(r"\s*[(\[（【].*$|\s+-\s.*$", "", title).strip() or title


def _fingerprint_agrees(c: musicdb.DbCandidate, titles: list[str], artists: list[str], text: str,
                        session: Session | None = None) -> tuple[bool, bool]:
    """Does the video (title / channel / parsed names) name this recording's title, and one of its artists?
    Names may be in another script ('米津玄師' == 'Kenshi Yonezu'); known alternative names count too."""
    base = _base_title(clean_db_title(c.title))  # 'NEXT TO YOU -Rhodes Version-' -> 'NEXT TO YOU'
    title_ok = any(romaji.same_name(base, t, 85) or romaji.same_name(c.title, t, 85) for t in titles) \
        or romaji.contained(base, text)
    c_artists = list(c.artists)
    if session is not None:
        c_artists += [n for a in c.artists for n in aliases.names(session, "artist", a)]
    artist_ok = any(romaji.same_name(ca, a, 85) for ca in c_artists for a in artists) \
        or any(romaji.contained(ca, text) for ca in c_artists if len(romaji.fold(ca)) >= 3)
    return title_ok, artist_ok


def _other_script(title: str, titles: list[str]) -> bool:
    """Is the recording's title in Japanese where the video writes it in Latin letters ('僕の戦争' vs 'My War')?
    (Not the other way round: a Latin database title for a Japanese video title would have matched by its
    reading if it were the same song - '行方知れず' is not 'Episode X'.)"""
    return romaji.has_japanese(title) and bool(titles) and not any(romaji.has_japanese(t) for t in titles)


def _fingerprint_lookup(session: Session, track: Track, cfg: Config):
    """What AcoustID says the downloaded file is: [(score, recording)]. None if it can't be asked (no key, no
    fpcalc, no file); a MatchResult("error") saying why when it gave nothing."""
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
            # (about 1 s of local work: kept across the runs of a replay unit)
            duration, fp = replay.remember(fingerprint.fingerprint, absolute_path(cfg, f), fpcalc)
            f.fingerprint = f"{duration:.0f}:{fp}"
            session.add(f)
        # (kept whole in a replay unit: its error message reads the answer's body once)
        matches = replay.remember(fingerprint.lookup, cfg.acoustid_api_key.strip(), duration, fp)
    except http.ProviderDown as e:
        http.note_outage("acoustid", e)
        return musicdb.MatchResult("error", note="Fingerprint skipped: AcoustID is paused after an error "
                                                 "or today's budget is used up")
    except Exception as e:  # noqa: BLE001 - the name searches still run, but say why
        http.note_outage("acoustid", e)
        return musicdb.MatchResult("error", note=f"Fingerprint failed: {str(e)[:150]}")
    http.note_answer("acoustid")
    if not matches:
        return musicdb.MatchResult("error", note="Fingerprint: AcoustID doesn't know this recording")
    return matches


def _fingerprint_match(session: Session, track: Track, cfg: Config, rejected: set[str], src=None
                       ) -> musicdb.MatchResult | None:
    """Identify the downloaded file by its sound (AcoustID). None if not possible (no key, no fpcalc, no file).

    One fingerprint often matches several MusicBrainz recordings (the original, covers, re-releases, recordings
    filed under a wrong name). The one the video agrees with wins: same variant first, then the one whose title
    and artist the video names, then the most confirmed one. A recording whose title the video doesn't mention,
    or by another artist than the video names (a cover?), is only a "doubt" for you to decide."""
    matches = _fingerprint_lookup(session, track, cfg)
    if matches is None or isinstance(matches, musicdb.MatchResult):
        return matches
    good = [(score, c) for score, c in matches if score >= fingerprint.MIN_SCORE and c.id not in rejected]
    if not good:
        best = max(score for score, _ in matches)
        return musicdb.MatchResult("error", note=f"Fingerprint: no confident match (best {best:.0%})")
    label = musicdb.VARIANT_LABELS
    # (an edit is made from the original recording: that one counts as the same version)
    same = [(score, c) for score, c in good if musicdb.detect_variant(c.title)
            in ((track.variant, "original") if track.variant == "edit" else (track.variant,))]
    if not same:  # The audio IS that recording, but our variant label disagrees: let the user decide.
        c = good[0][1]
        c_variant = musicdb.detect_variant(c.title)
        return musicdb.MatchResult("doubt", c, f"The audio matches the {label.get(c_variant, c_variant)} recording "
                                               f"in MusicBrainz, but this song is marked "
                                               f"{label.get(track.variant, track.variant)}: is the variant right?")
    titles, artists, text = _reference_names(session, track, src)

    def agrees(c: musicdb.DbCandidate) -> tuple[bool, bool]:
        """Title / artist agreement, reading the video's 'X - Y' either way round ('Monochrome no kiss - SID')."""
        straight = _fingerprint_agrees(c, titles, artists, text, session)
        if titles and artists and not all(straight):
            swapped = _fingerprint_agrees(c, artists, titles, text, session)
            if sum(swapped) > sum(straight):
                return swapped
        return straight

    def other_script(c: musicdb.DbCandidate) -> bool:
        return _other_script(c.title, titles) or (bool(artists) and _other_script(c.title, artists)
                                                   and _fingerprint_agrees(c, artists, titles, text, session)[1])

    ranked = []
    for score, c in same:
        title_ok, artist_ok = agrees(c)
        credited = sum(1 for a in artists if any(romaji.same_name(a, ca, 85) for ca in [*c.artists, *c.native_artists]))
        # A Japanese title for a video written in Latin letters may be the same song ('恋愛サーキュレーション' for
        # 'Renai Circulation'): it ranks like a named title, so a cover that happens to use the Latin spelling
        # doesn't win over the much more confirmed original (popularity decides between them)
        title_fit = title_ok or other_script(c)
        ranked.append(((title_fit, artist_ok, credited, round(score, 2), c.popularity), c, title_ok, artist_ok, score))
    ranked.sort(key=lambda x: x[0], reverse=True)
    _key, c, title_ok, artist_ok, score = ranked[0]
    sure = f"{score:.0%}"  # of the recording that is used, not of the best-scored one
    by = ", ".join(c.artists) or c.artist
    named = [a for a in artists if a and not romaji.same_name(a, track.series or "\0", 90)
             and not voices.is_voice(a)  # '重音テトSV' is the voice, not a conflicting producer
             and not _LABELS.search(a)]  # 'MONOGATARI Series' (a '- Topic' channel) is no artist
    if not text or not titles:  # the video names no song: the sound decides
        return musicdb.MatchResult("matched", c, f"identified by its sound (AcoustID, {sure} sure)")
    if not title_ok and not artist_ok and artists and _other_script(c.title, artists) \
            and _fingerprint_agrees(c, artists, titles, text, session)[1]:
        artist_ok = True  # 'Monochrome no kiss - SID' read the other way round: シド is SID
    if not title_ok and (artist_ok or not named) and other_script(c):
        # '僕の戦争' for a video called 'My War', '空色デイズ' for 'Sorairo Days': the same song, written in another
        # script or language - the artist (or the lack of any other name) and the sound agree.
        return musicdb.MatchResult("matched", c, f"identified by its sound (AcoustID, {sure} sure; the database "
                                                 f"writes the title “{c.title}”)")
    if not title_ok:
        return musicdb.MatchResult("doubt", c, f"The audio matches \u201c{c.title}\u201d by {by} (AcoustID, {sure} "
                                               f"sure), but the video title doesn't name that song: is it right?",
                                   conflict="title")
    if not artist_ok and named:
        return musicdb.MatchResult("doubt", c, f"The audio matches \u201c{c.title}\u201d by {by} (AcoustID, {sure} "
                                               f"sure), but the video names {named[0]}: a cover or a mislabeled "
                                               "recording?", conflict="artist")
    return musicdb.MatchResult("matched", c, f"identified by its sound (AcoustID, {sure} sure)")


def _same_recording(session: Session, a: musicdb.DbCandidate, b: musicdb.DbCandidate) -> bool:
    """Two entries for the same recording. Same id (a MusicBrainz entry against the fingerprint's recordings), or,
    across databases, judged like a fingerprint against the video: one artist in common (known alternative names
    count) and the same title. Titles in different scripts can't be compared ('僕の戦争' / 'My War'): the artist
    decides then."""
    if a.id == b.id:
        return True

    def names(c: musicdb.DbCandidate) -> list[str]:
        own = [*c.artists, *c.native_artists, *c.performers]
        return [*own, *(n for x in own for n in aliases.names(session, "artist", x))]

    if not any(romaji.same_name(x, y, 85) for x in names(a) for y in names(b)):
        return False
    ta, tb = _base_title(clean_db_title(a.title)), _base_title(clean_db_title(b.title))
    return romaji.same_name(ta, tb, 85) or romaji.has_japanese(ta) != romaji.has_japanese(tb)


def check_track(session: Session, track: Track, cfg: Config, accept: str = "", _retry: bool = False,
                own: musicdb.DbCandidate | None = None, log: http.AskLog | None = None,
                had_entry: bool = False, was_open: dict | None = None) -> str:
    """Returns the new db_status. accept: the id of a doubtful entry you chose to use anyway ("Use found DB Entry").
    own: the one entry to judge ("Add own DB Entry", or the entry of "Use found DB Entry" read by its id): nothing
    else is searched. It is a match only if it passes the same checks as a found entry (names, version, length,
    fits the video) and the audio fingerprint of the file doesn't point elsewhere; else it is a doubt. It is never
    discarded.
    log: the services asked so far (http.asking), filled meanwhile; log.open: the steps left open (search_log).
    had_entry: the song has an entry. If a service didn't respond and no music database has a match, the search says
    nothing about it: "unavailable", nothing is filled in and app.run_check puts the song back."""
    log = log if log is not None else http.AskLog()
    theme_song = None if _retry else _theme_song(track)
    src = names_source(session, track)  # "the video" of the rules: the song's own, also after a replacement
    # (a song imported from a file: the file's own length)
    yt_duration = src.duration if src and src.duration else (track.file_tags or {}).get("duration")
    was_open = track.data_open if was_open is None else was_open
    title_names, artist_names, queries = _search_queries(session, track)
    rejected = set(track.db_rejected or [])
    result: musicdb.MatchResult | None = None
    doubt: musicdb.MatchResult | None = None
    failures = attempts = 0
    via_text = False
    how = ""  # fingerprint | name | swapped | text | description | anime

    def silent(provider, e: Exception) -> int:
        """1 if the database gave no usable answer, noted in the log."""
        if not http.unusable(e):
            return 0
        service = musicdb.SERVICE_OF.get(provider, "music database")
        log.note(service, http.error_words(service, e), "entry")
        return 1

    def chosen(r: musicdb.MatchResult) -> musicdb.MatchResult:
        """The doubtful entry you chose is a match."""
        if accept and r.status == "doubt" and r.candidate is not None and r.candidate.id == accept:
            return musicdb.MatchResult("matched", r.candidate, f"Your choice (the search had doubts: {r.note})")
        return r

    def keep_doubt(r: musicdb.MatchResult) -> None:
        """The first doubt is kept, but one whose names fit the video (only the length / version is unsure) is
        a better guess than one the video contradicts."""
        nonlocal doubt
        if r.status == "doubt" and (doubt is None or (doubt.conflict and not r.conflict)):
            doubt = r

    searching = own is None
    if own is not None:
        r = entry_fits(session, track, src, musicdb.best_match(title_names, artist_names, track.variant, yt_duration,
                                                               [own]), "name")
        if r.status != "matched" and r.candidate is None:
            by = ", ".join(own.artists) or own.artist
            r = musicdb.MatchResult("doubt", own, f"The entry \u201c{own.title}\u201d by {by} doesn't fit the names "
                                                  f"of the video ({r.note or 'another title or artist'}): is it right?",
                                    conflict="names")
        heard = _fingerprint_lookup(session, track, cfg)
        if isinstance(heard, list):
            # The audio has its say too: a recording by other artists (a cover?), or another song of theirs
            sure = [c for score, c in heard if score >= fingerprint.MIN_SCORE]
            if sure and not any(_same_recording(session, own, c) for c in sure):
                c = sure[0]
                r = musicdb.MatchResult("doubt", own, f"The audio sounds like \u201c{c.title}\u201d by "
                                                      f"{', '.join(c.artists) or c.artist} (AcoustID), not like this "
                                                      f"entry: is it right?", conflict=r.conflict or "audio")
            elif sure and accept and "AcoustID" in (track.db_note or ""):
                how = "fingerprint"
        fits = not r.conflict
        r = chosen(r)
        if r.status == "matched":
            # an entry the video contradicts, used anyway: its names replace the video's, nothing is learned from them
            result, how, via_text = r, how or "name", not fits
        else:
            doubt = r

    fp = _fingerprint_match(session, track, cfg, rejected, src) if searching else None
    if fp is not None:
        fp = chosen(fp)
    fp_note = fp.note if fp is not None and fp.status == "error" else ""
    blocked: musicdb.DbCandidate | None = None
    if fp is not None:
        if fp.status == "matched":
            result, via_text, how = fp, True, "fingerprint"  # the audio itself identified the song: take the database's names
        elif fp.status == "doubt":
            doubt = fp
            if fp.conflict:
                # The audio is "KICK BACK" by Lunywoo (a cover) / "Episode X", but the video says otherwise. The
                # song's current names may have come from that wrong recording: never confirm it by name, and
                # search with what the video itself says.
                blocked, via_text = fp.candidate, True
                ref_titles, ref_artists, _text = _reference_names(session, track, src)
                title_names = [*dict.fromkeys([*ref_titles, *title_names])]
                artist_names = [*dict.fromkeys([*ref_artists, *artist_names])]
                if ref_titles:
                    queries = [(prov, ref_titles[0], ref_artists[0] if ref_artists else "")
                               for prov in musicdb.PROVIDERS] + queries

    def allowed(c: musicdb.DbCandidate) -> bool:
        """Not an entry you marked as wrong, nor the recording the audio fingerprint disputes."""
        if c.id in rejected:
            return False
        if blocked is None:
            return True
        return not (romaji.same_name(_base_title(c.title), _base_title(blocked.title), 88)
                    and any(romaji.same_name(a, b, 85) for a in c.artists for b in blocked.artists))

    for provider, q_title, q_artist in (queries if searching and not (result and result.status == "matched") else []):
        attempts += 1
        try:
            candidates = provider(q_title, q_artist)
        except Exception as e:  # noqa: BLE001 - outage: try the next database
            failures += silent(provider, e)
            continue
        pool = [c for c in candidates if allowed(c)]
        for _ in range(len(pool) + 1):
            r = chosen(entry_fits(session, track, src, musicdb.best_match(title_names, artist_names, track.variant,
                                                                          yt_duration, pool), "name"))
            if r.status != "doubt" or r.conflict != "names" or r.candidate not in pool:
                break
            keep_doubt(r)  # the best entry doesn't fit the video: maybe the next one does (same title, other artist)
            pool = [c for c in pool if c != r.candidate]
        if r.status == "matched":
            result, how = r, "name"
            break
        keep_doubt(r)
        if r.status == "not_found" and result is None:
            result = r  # keep the most informative "not found" note

    if searching and not (result and result.status == "matched") and track.title and track.artist \
            and not track.is_locked("title") and not track.is_locked("artist") and musicdb.PROVIDERS:
        # 「Friend Shitai - Gakuen Seikatsubu」: maybe title and artist are the other way round
        swapped_titles = [n for a in split_artists(track.artist) for n in aliases.names(session, aliases.title_kind(track), a)]
        swapped_artists = [n for n in aliases.names(session, "artist", track.title)]
        provider = musicdb.PROVIDERS[0]
        attempts += 1
        try:
            candidates = [c for c in provider(split_artists(track.artist)[0], track.title) if allowed(c)]
        except Exception as e:  # noqa: BLE001
            failures += silent(provider, e)
            candidates = []
        r = chosen(entry_fits(session, track, src, musicdb.best_match(swapped_titles, swapped_artists, track.variant,
                                                                      yt_duration, candidates), "swapped"))
        if r.status == "matched":
            r.note = r.note or "found with title and artist swapped"
            result, via_text, how = r, True, "swapped"
        else:
            keep_doubt(r)

    if searching and not (result and result.status == "matched") and track.artist and aliases.is_latin(track.title) \
            and musicdb.musicbrainz_search in musicdb.PROVIDERS:
        # 'Chiki Chiki Bang Bang' by QUEENDOM is only 'チキチキバンバン' in MusicBrainz: the artist's recordings whose
        # title reads like ours
        attempts += 1
        try:
            recordings = [c for c in musicdb.musicbrainz_artist_recordings(split_artists(track.artist)[0]) if allowed(c)]
        except Exception as e:  # noqa: BLE001
            failures += silent(musicdb.musicbrainz_search, e)
            recordings = []
        alike = [c for c in recordings if romaji.has_japanese(c.title)
                 and any(romaji.same_name(_base_title(c.title), t, 80) for t in title_names)]
        if alike:
            r = chosen(entry_fits(session, track, src, musicdb.best_match(
                [*title_names, *(c.title for c in alike)], artist_names, track.variant, yt_duration, alike), "name"))
            if r.status == "matched":
                result, how = r, "name"
            else:
                keep_doubt(r)

    if searching and not (result and result.status == "matched") and src and src.title:
        # Fallback: search with the original YouTube title and accept only entries whose title AND artist
        # both appear in it. Works even when the title was parsed wrong (swapped title/artist, clutter).
        text = f"{src.title} {src.uploader}"
        queries = musicdb.free_text_queries(src.title, series=track.series)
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
                    candidates = [c for c in provider(q, "") if allowed(c) and c.id not in seen]
                except Exception as e:  # noqa: BLE001
                    failures += silent(provider, e)
                    break
                seen.update(c.id for c in candidates)
                r = chosen(entry_fits(session, track, src, musicdb.match_in_text(text, track.variant, yt_duration,
                                                                                 candidates), "text"))
                if r.status == "matched":
                    result, via_text, how = r, True, "text"
                    break
                keep_doubt(r)

    if searching and not (result and result.status == "matched") and src is not None and cfg.use_descriptions:
        for hint_title, hint_artist in musicdb.description_hints(_description(session, src, cfg)):
            hint_artists = split_artists(hint_artist)
            for provider in [p for p in musicdb.PROVIDERS][:2]:
                attempts += 1
                try:
                    candidates = [c for c in provider(hint_title, hint_artists[0] if hint_artists else "")
                                  if allowed(c)]
                except Exception as e:  # noqa: BLE001
                    failures += silent(provider, e)
                    continue
                r = chosen(entry_fits(session, track, src, musicdb.best_match(
                    [hint_title], hint_artists, track.variant, yt_duration, candidates), "description"))
                if r.status == "matched":
                    r.note = r.note or "found via the video description"
                    result, via_text, how = r, True, "description"
                    break
                keep_doubt(r)
            if result and result.status == "matched":
                break

    entry_open = searching and not (result and result.status == "matched") and bool(log.silent("video", "names", "entry"))
    if entry_open and had_entry:
        log.open = ["entry"]
        track.db_status = "unavailable"
        return track.db_status

    track.db_checked_at = utcnow()
    track.db_dirty = track.db_stale = False
    if result and result.status == "matched":
        track.db_status = "matched"
        track.user_approved = False  # "approved without a DB entry" is over: it has one now
        _apply_entry(session, track, cfg, src, result, via_text)
        judge_data(session, track, src, how, candidate=result.candidate, was_open=was_open)
        log.open = _open_steps(session, track, cfg, log, False, theme_song, result.candidate)
        session.add(track)
        return track.db_status

    guessed = False
    if doubt:
        c = doubt.candidate
        if not doubt.conflict and not track.user_approved:  # (names you approved as they are stay)
            # Only the length / version is unsure, the names fit the video: the entry is the best guess, filled in
            # for you to approve, correct or reject (the Data step stays orange).
            _apply_entry(session, track, cfg, src, musicdb.MatchResult("doubt", c, doubt.note), True, cover=False)
            guessed = True
        track.db_status, track.db_source, track.db_id, track.db_url = "doubt", c.provider, c.id, c.url
        remember_entry(track, c)
        track.db_note, track.db_cover_url = doubt.note, ""
    elif track.name_source in ANIME_SONG_SOURCES and failures < attempts:
        # Song title + artist came from an anime theme database, but no music database has it.
        track.db_status, track.db_source, track.db_id = "matched", track.name_source, ""
        track.db_url = track.name_source_url
        track.db_note = "Found in an anime theme database (length not verified: check the version yourself)"
        how = "anime"
        if track.name_source in (track.db_rejected or []):
            track.db_status, track.db_source = "not_found", ""
            track.db_note = "You marked the anime database entry as wrong"
    elif attempts and failures == attempts:
        track.db_status, track.db_note = "unavailable", "Databases unreachable; search again later"
        track.db_dirty = True
    else:
        track.db_status, track.db_source, track.db_id, track.db_url, track.db_cover_url = "not_found", "", "", "", ""
        track.db_note = (result.note if result else "") or "no matching entry"
    if fp_note:  # say why the audio fingerprint didn't decide it
        track.db_note = f"{track.db_note} · {fp_note}" if track.db_note else fp_note
    if track.db_status != "unavailable":
        dirty = track.db_dirty
        if not guessed:
            # series / Info can be cleaned even without a match
            changed = anime_info.enrich_anime(session, track, cfg, src)
            credit_producer(session, track, src)
            if not _retry and {"title", "artist"} <= set(changed):
                # the anime database had title and artist the other way round: search the music databases again
                return check_track(session, track, cfg, accept, _retry=True, own=own, log=log,
                                   was_open=was_open)
        track.db_dirty = dirty
        judge_data(session, track, src, how, guessed=guessed, was_open=was_open)
    log.open = _open_steps(session, track, cfg, log, entry_open)
    session.add(track)
    return track.db_status


THEME_SOURCES = ("AnisongDB", *ANIME_SONG_SOURCES)


def _theme_song(track: Track) -> tuple[str, list[str]] | None:
    """(title, artists) of the opening / ending the names from the video come from (naming.detect found it in an anime
    database), None if they are only what the video says."""
    return (track.title, split_artists(track.artist)) if track.name_source in THEME_SOURCES else None


def _open_steps(session: Session, track: Track, cfg: Config, log: http.AskLog, entry_open: bool,
                theme_song: tuple[str, list[str]] | None = None, c: musicdb.DbCandidate | None = None) -> list[str]:
    """The steps of a search without a conclusive result because a service didn't respond (docs/states.md, "Incomplete")."""
    out = ["entry"] if entry_open else []
    if cfg.anime_lookup and track.category == "Anime" and not (track.is_locked("series") and track.is_locked("theme")):
        # without a sure entry the anime was looked up with a guess, which a silent service might have corrected
        if entry_open or log.silent("anime") and not (
                "anilist" not in log.silent("names", "anime") and _same_song(session, theme_song, c)):
            out.append("anime")
    if log.silent("producer"):
        out.append("producer")
    silent = log.silent("latin")  # the artist's Latin name is asked of MusicBrainz, the title's of the Western stores
    if "musicbrainz" in silent and unreadable(track, "artist") \
            or set(silent) - {"musicbrainz"} and unreadable(track, "title"):
        out.append("latin")
    if log.silent("cover"):  # (one address: it wasn't loaded)
        out.append("cover")
    return out


def _same_song(session: Session, song: tuple[str, list[str]] | None, c: musicdb.DbCandidate | None) -> bool:
    """Is the opening / ending found from the video the song of the entry? Then its anime is right."""
    if song is None or c is None:
        return False
    title, artists = song
    names = [n for a in artists for n in aliases.names(session, "artist", a)]
    return romaji.same_name(_base_title(clean_db_title(c.title)), _base_title(title), 85) \
        and any(romaji.same_name(n, a, 85) for n in names for a in [*c.artists, *c.native_artists])


def names_verified(track: Track) -> bool:
    """The title and artist come from a matched entry of a music database, or you locked them. Not verified: what the
    video says, a hint, the best guess of an unsure entry."""
    return track.db_status == "matched" and bool(track.db_id) \
        or track.is_locked("title") and track.is_locked("artist")


@http.step("details")
def _apply_entry(session: Session, track: Track, cfg: Config, src, result: musicdb.MatchResult, via_text: bool,
                 cover: bool = True) -> None:
    """Fill the song from a database entry: artists, title, year, cover, voices, romaji, anime (locked fields
    are never touched). Used for a match, and for the best guess of a doubt (cover=False)."""
    c = result.candidate
    parts = split_artists(track.artist)
    track.db_source, track.db_id, track.db_url = c.provider, c.id, c.url
    remember_entry(track, c)
    track.db_note = result.note
    track.db_cover_url = c.cover_url if cover else ""
    video_voices = [a for a in split_artists(track.artist) if voices.is_voice(a)]
    video_voices += [a for a in split_artists(_parse_video(src.title, src.uploader).artist)
                     if voices.is_voice(a)] if src is not None and src.title else []
    if via_text and not any(romaji.same_name(p, a, 85) for p in parts if not voices.is_voice(p)
                            for a in [*c.artists, *c.native_artists]):
        # The parsed artists are only kept if the entry agrees with one of them ('Camellia feat. Nanahira' ->
        # Camellia credited: Nanahira stays); else the parse was wrong (that's why the normal search failed).
        parts = []
        if result.note == "" and result.status == "matched":
            result.note = "found by name; the audio fingerprint pointed to another recording"
        track.db_note = result.note
    else:
        _learn_aliases(session, track, c, parts)
    # Artist list from the database (romaji kept); locked fields are never touched.
    # 'Blumenkranz feat. Paperblossom - EDM [dj-Jo Remix]': a parsed "artist" named like the song is the song
    song = romaji.fold(_base_title(clean_db_title(c.title)))
    parts = [p for p in parts if romaji.fold(p) != song or any(romaji.fold(a) == song for a in c.artists)]
    db_artists = merge_ampersand_groups(_localized_artists(session, parts, c.artists, track.id))
    # Remixes: the database's credit as it is, no remixer added back from the title
    artist, _ = finalize(join_artists(db_artists), track.title, "original")
    if artist and artist != track.artist:
        set_field(session, track, "artist", artist, origin="database")
    automatic.found(track, "artist", artist)
    # Title: an unlocked title is only a guess / search hint, so the database's title replaces it even when it is
    # spelled quite differently. Cleaned like everything else: version info and producer credits are dropped,
    # "feat. X" moves to the artists. Romaji first: a Latin title is not replaced by a Japanese-script one
    # (that one is remembered as an alternative name instead).
    db_featured, db_title = finalize("", clean_db_title(c.title), track.variant)
    if track.variant == "edit" and db_title and "edit" not in db_title.lower():
        # The entry is the original: the kind of edit stays in the title, as a remix keeps its remixer
        kind = edit_kind(track.title) or (edit_kind(src.title) if src is not None else "")
        db_title = f"{db_title} ({kind})" if kind else db_title
    if db_title and (aliases.is_latin(db_title) or not aliases.is_latin((track.auto_values or {}).get("title") or "")):
        automatic.found(track, "title", db_title)
    if db_title and db_title != track.title and not track.is_locked("title"):
        if aliases.is_latin(db_title) or not aliases.is_latin(track.title):
            aliases.add(session, aliases.title_kind(track), db_title, [track.title], c.provider, guess=True)
            set_field(session, track, "title", db_title, origin="database")
        else:
            aliases.add(session, aliases.title_kind(track), track.title, [db_title], c.provider, guess=True)
    if db_featured:
        set_field(session, track, "artist", join_artists(merge_ampersand_groups(
            [*split_artists(track.artist), *split_artists(db_featured)])), origin="database")
    if not track.year and c.year:
        set_field(session, track, "year", c.year, origin="database")
    if c.year:
        automatic.found(track, "year", c.year)
    if cover and track.cover_source not in OWN_COVERS and c.cover_url:
        with http.step("cover"):
            apply_cover(track, [c.cover_url], "database")
    _credit_people_and_voices(session, track, src, video_voices, c)
    anime_info.romanize(session, track, src, c)
    anime_info.enrich_anime(session, track, cfg, src, c)
    _drop_series_artists(session, track, c)
    _same_person_names(session, track)
    track.db_dirty = False  # our own database fills don't count as "changed since the check"


# ---------------- how far the text data can be trusted (the "Data" step) ----------------

def _video_names(src) -> tuple[str, str, list[str], str, str]:
    """(video title + channel, parsed title or '' if the video names no song, parsed artists without voices,
    parsed series, channel)."""
    if src is None or not src.title:
        return "", "", [], "", ""
    p = _parse_video(src.title, src.uploader)
    artists = [a for a in split_artists(p.artist) if a and not voices.is_voice(a)
               and not (p.series and romaji.same_name(a, p.series, 90))]
    return (f"{src.title} {src.uploader or ''}", p.title if p.title_found else "", artists,
            clean_series_name(p.series) or p.series, src.uploader or "")


def data_conflicts(session: Session, track: Track, src, how: str = "", title: str | None = None,
                   artists: list[str] | None = None) -> list[str]:
    """What the video contradicts (a match must fit the video). Empty list = everything fits.

    Without title/artists: the song's own title / artist / series are judged; fields you locked or gave as a hint
    are yours and not judged. With title/artists: a database entry's names are judged before it is accepted; your
    hints and locked names then count as what the video says (hint "lisa" fits "LiSA")."""
    text, v_title, v_artists, v_series, channel = _video_names(src)
    if not text:
        return []
    if how == "description" and src is not None:  # found through the description: it's what the video says
        text = f"{text} {src.description or ''}"
        v_title = ""
    entry = title is not None
    trusted = lambda f: track.is_locked(f) or track.is_hinted(f)  # noqa: E731
    out: list[str] = []

    ref_titles = [v_title] if v_title else []
    if entry and trusted("title"):
        ref_titles.append(track.title)
    check_title = title if entry else ("" if trusted("title") else track.title)
    if check_title and ref_titles:
        names = [check_title, *aliases.names(session, aliases.title_kind(track), check_title)]
        if not any(romaji.same_name(_base_title(n), r, 85) or romaji.same_name(n, r, 85)
                   for n in names for r in ref_titles) \
                and not any(romaji.contained(_base_title(n), text) for n in names):
            out.append(f"the video title doesn't name \u201c{check_title}\u201d")

    series_names = aliases.names(session, "series", track.series) if track.series else []
    series_fits = bool(v_series) and any(
        romaji.same_name(n, v_series, 80) or romaji.contained(n, text) or romaji.contained(v_series, n)
        for n in series_names)

    # The anime's own channel ('MONOGATARI Series - Topic') is not an artist of the song
    series_folds = [romaji.fold(n) for n in [*series_names, v_series] if n]
    ref_artists = [a for a in v_artists if not (
        len(core := romaji.fold(_SERIES_WORDS.sub(" ", a))) >= 4 and any(core in n for n in series_folds))]
    if entry and trusted("artist"):
        ref_artists += [a for a in split_artists(track.artist) if not voices.is_voice(a)]
    check = artists if entry else ([] if trusted("artist") else split_artists(track.artist))
    parts = [a for a in check if not voices.is_voice(a)]
    if parts:
        names = [n for a in parts for n in aliases.names(session, "artist", a)]
        in_video = any(romaji.contained(n, text) for n in names if len(romaji.fold(n)) >= 3) \
            or any(romaji.same_name(n, a, 85) for n in names for a in ref_artists) \
            or bool(channel and any(romaji.similarity(n, channel) >= 75 for n in names))
        if ref_artists and not in_video:
            out.append(f"the video names {', '.join(ref_artists)}, not {', '.join(parts)}")
        elif not ref_artists and not in_video and how not in ("fingerprint", "anime") and not series_fits:
            # 'Bad Apple!!', 'Petals': a title alone (hundreds of covers share it). Title + anime is specific
            # enough ('Steins;Gate Opening - Hacking to the Gate').
            out.append(f"the video names no artist: {', '.join(parts)} was found by the title alone")

    if not entry and v_series and track.series and not trusted("series") and not series_fits:
        out.append(f"the video names the series {v_series}, not {track.series}")
    return out


def entry_fits(session: Session, track: Track, src, r: musicdb.MatchResult, how: str) -> musicdb.MatchResult:
    """An entry whose title or artist the video contradicts is only a doubt."""
    if r.status != "matched" or r.candidate is None:
        return r
    c = r.candidate
    problems = data_conflicts(session, track, src, how, title=clean_db_title(c.title),
                              artists=[*c.artists, *c.native_artists])
    if not problems:
        problems = _anime_connection(session, track, src, c)
    if not problems:
        return r
    by = ", ".join(c.artists) or c.artist
    return musicdb.MatchResult("doubt", c, f"Found \u201c{c.title}\u201d by {by}, but {problems[0]}: is it right?",
                               conflict="names")


def _series_song(title: str, artists: list[str], series: str):
    from music_organizer.metadata import anime  # noqa: PLC0415
    return anime.find_song([title], artists, series)


SERIES_SONG = _series_song  # tests replace this (no network)


def _anime_connection(session: Session, track: Track, src, c: musicdb.DbCandidate) -> list[str]:
    """When the video names the anime but no artist ('Parasyte _ Next to you'), an entry
    found by its title must be connected to that anime: its album names it, or the anime song database lists the
    song for it. ('Next To You' by Ben L'oncle Soul is another song of the same name.)"""
    text, _v_title, v_artists, v_series, channel = _video_names(src)
    if not v_series or v_artists or track.is_locked("artist") or track.is_hinted("artist"):
        return []
    names = [n for a in [*c.artists, *c.native_artists] for n in aliases.names(session, "artist", a)]
    if any(romaji.contained(n, text) for n in names if len(romaji.fold(n)) >= 3) \
            or (channel and any(romaji.similarity(n, channel) >= 75 for n in names)):
        return []  # the video does name the artist (channel / title)
    series_names = [v_series, *(aliases.names(session, "series", track.series) if track.series else [])]
    album_series = anime_info.soundtrack_series(c.album) if c.album else ""  # 'Kiseijuu ... Original Soundtrack'
    if c.album and any(romaji.contained(n, c.album) or (album_series and romaji.same_name(album_series, n, 80))
                       for n in series_names if len(romaji.fold(n)) >= 4):
        return []
    try:
        found = SERIES_SONG(clean_db_title(c.title), list(c.artists), v_series)
    except Exception:  # noqa: BLE001
        found = None
    if found is not None and any(romaji.same_name(a, n, 85) for group in found.artist_names for n in group
                                 for a in c.artists):
        return []
    return [f"nothing connects it to {v_series} (the video names no artist)"]


def unreadable_names(track: Track) -> list[str]:
    """Names written only in Japanese script (no Latin letters): you can't read them, so they need a look.
    Mixed names ('deadman 死人') are fine; so are names you locked or gave as a hint."""
    out = []
    for f, label in (("title", "title"), ("artist", "artist"), ("series", "series")):
        out += [f"the {label} “{n}” is only in Japanese script" for n in unreadable(track, f)]
    return out


def unreadable(track: Track, field: str) -> list[str]:
    """The names in this field that are only in Japanese script (unreadable_names)."""
    if track.is_locked(field) or track.is_hinted(field):
        return []
    names = split_artists(track.artist) if field == "artist" else [getattr(track, field)]
    return [n for n in names if n and romaji.has_japanese(n) and not re.search(r"[A-Za-z]", n)]


def judge_data(session: Session, track: Track, src, how: str = "", guessed: bool = False,
               candidate: musicdb.DbCandidate | None = None, was_open: dict | None = None) -> None:
    """Set data_status / data_note after a database check, and which of title, artist and year it didn't confirm
    (Track.data_open; series and Info: anime_info.enrich_anime, before this). An approval stays only while the judgement
    is the same (was_open: the open fields before the check; None: not kept then, not compared).
    guessed: the names were filled from a doubtful entry (best guess): orange until you approve or correct them."""
    old = (track.data_status, track.data_note)
    out = {f: why for f, why in (track.data_open or {}).items() if f in ("series", "theme")}
    if guessed:
        track.data_status = "conflict"
        track.data_note = (f"Best guess from an unsure {track.db_source or 'database'} entry: use the entry, "
                           "correct the names, or mark the entry as wrong")
        out |= dict.fromkeys(("title", "artist", "year"), f"best guess from an unsure {track.db_source or 'database'} entry")
    elif track.db_status == "matched":
        conflicts = data_conflicts(session, track, src, how) + unreadable_names(track)
        track.data_status = "conflict" if conflicts else "confident"
        track.data_note = "; ".join(conflicts).capitalize() if conflicts else \
            f"Found in {track.db_source or 'a database'} and it fits the video"
        for text in conflicts:
            f = _field_of(text)
            out[f] = f"{out[f]}; {text}" if f in out else text
        if candidate is not None and candidate.year and track.year != candidate.year \
                and (track.is_hinted("year") or track.file_tags):
            out["year"] = f"the entry says {candidate.year}"
        elif candidate is not None and not candidate.year and track.is_hinted("year"):
            out["year"] = "the entry has no year"
    elif track.db_status == "unavailable":
        return
    else:
        track.data_status, track.data_note = "unverified", "No database confirmed these names"
        if track.category == "Anime" and track.series_id and not names_verified(track):
            track.data_note += "; the anime was looked up with them"
        out |= dict.fromkeys(("title", "artist", "year"), "no database entry confirms it")
    track.data_open = {f: why for f, why in out.items() if f in ("title", "artist") or getattr(track, f)}
    for f in ("title", "artist", "series", "theme", "year"):  # a hint the search confirmed is what it found
        if track.is_hinted(f) and f not in track.data_open:
            automatic.found(track, f, getattr(track, f))
    if (track.data_status, track.data_note) != old or was_open is not None and was_open != track.data_open:
        track.data_approved = False
    session.add(track)


def _field_of(conflict: str) -> str:
    """Which field a sentence of data_conflicts / unreadable_names is about."""
    if conflict.startswith(("the video title doesn't", "the title")):
        return "title"
    return "series" if conflict.startswith(("the video names the series", "the series")) else "artist"


# Cover sources you chose: your upload, no cover. Nothing automatic replaces them.
# (database and youtube are the automatic ones: the cover follows the database entry.)
OWN_COVERS = ("manual", "none")


def apply_cover(track: Track, urls: list[str], source: str) -> bool:
    """The first of these images that can be loaded becomes the cover (kept from before: not loaded again)."""
    origin = cover_origin(source, urls)
    jpeg = kept_cover(get_data_dir(), track.id, origin)
    if jpeg is None:
        saved = saved_thumbnail(urls) if source == "youtube" else None
        img = saved.read_bytes() if saved else fetch_image(urls)
        if not img:
            return False
        try:
            jpeg = normalize_cover(img)
        except Exception:  # noqa: BLE001
            return False
    track.cover_path = save_cover(get_data_dir(), track.id, jpeg, origin)
    track.cover_source = source
    track.updated_at = utcnow()
    return True


def redetect_cover(session: Session, track: Track, force: bool = False) -> str:
    """The automatic cover: the matched entry's, else the video's thumbnail. Returns what happened: kept |
    database | youtube | none (the cover stays as it was). Without force, a cover you chose (OWN_COVERS) is kept.
    force ("Automatic Cover"): the entry's cover couldn't be loaded because the service didn't respond: "failed", the
    thumbnail doesn't take its place."""
    if track.cover_source in OWN_COVERS and not force:
        return "kept"
    result, log = "none", http.AskLog()

    def failed() -> bool:
        return force and any(a.error for a in log.asked.values())
    with http.asking(log):
        if track.db_status == "matched" and track.db_cover_url and apply_cover(track, [track.db_cover_url], "database"):
            result = "database"
        elif failed():
            return "failed"
        else:
            src = preferred_source(session, track)
            if src is not None and apply_cover(track, source_thumbnails(src), "youtube"):
                result = "youtube"
    if result == "none" and failed():
        return "failed"
    if result == ("database" if track.db_status == "matched" and track.db_cover_url else "youtube"):
        search_log.close(track, "cover")
    session.add(track)
    return result


def is_thumbnail(track: Track) -> bool:
    return bool(track.cover_path) and track.cover_source in ("youtube", "")


def keep_cover(track: Track) -> None:
    """"Keep File Cover" / "Keep Thumbnail": it is your own cover now, no search replaces it."""
    track.cover_source, track.updated_at = "manual", utcnow()
    search_log.close(track, "cover")


def cover_not_automatic(track: Track, src: Source | None) -> bool:
    """"Automatic Cover" would change something: the cover isn't the one it takes (src: the song's video)."""
    if track.db_status == "matched" and track.db_cover_url:
        return not track.cover_path or track.cover_source != "database"
    return src is not None and bool(source_thumbnails(src)) and (not track.cover_path or track.cover_source != "youtube")


# ---------------- manual decisions (pipeline menus) ----------------

def approve(track: Track) -> None:
    """"Approve DB": you are done searching. Nothing else changes (names, entry, search logs); a search does nothing
    while the approval stands."""
    track.user_approved = True


def unapprove(track: Track) -> None:
    """"Remove DB approval": the Database state is what the last check said again."""
    track.user_approved = False


def _no_entry(session: Session, track: Track, status: str, note: str) -> None:
    """The song has no database entry any more: everything that came from one goes with it (your approvals, the
    judgement of the names, the database cover). The names are put back by the caller (naming.start_from_video)."""
    track.db_status, track.db_source, track.db_id, track.db_url, track.db_cover_url = status, "", "", "", ""
    track.db_note = note
    track.db_checked_at, track.db_dirty = (utcnow() if status else None), False
    track.db_edited = track.db_stale = False
    track.incomplete = {}
    track.user_approved = False
    track.data_status, track.data_note, track.data_approved = ("unverified", "No database confirmed these names",
                                                               False) if status else ("", "", False)
    # Nothing confirms the names any more (without a status: "not searched yet", verified._open)
    track.data_open = dict.fromkeys(verified.FIELDS, "not searched since you marked the entry as wrong") if status else {}
    if track.cover_source == "database":
        redetect_cover(session, track)  # the cover belonged to the entry
        if track.cover_source == "database":  # no thumbnail, or it couldn't be loaded now
            track.cover_path, track.cover_source = None, ""
    session.add(track)


def remember_entry(track: Track, c: musicdb.DbCandidate) -> None:
    """Keep what an entry is in words (song page). Only the found entry and the wrong ones are kept."""
    if c.id:
        keep = {track.db_id, c.id, *(track.db_rejected or [])}
        track.db_previews = {k: v for k, v in {**(track.db_previews or {}), c.id: musicdb.preview(c)}.items() if k in keep}


def has_entry(track: Track) -> bool:
    """A database entry is attached to the song: matched, unsure, or outdated (the name changed since)."""
    return bool(track.db_id) or track.db_status in ("matched", "doubt")


def mark_not_found(session: Session, track: Track) -> None:
    """"Mark wrong DB Entry": the found entry is wrong: forget it and never match it again. The next search may find
    another one: "Search DB"."""
    wrong = track.db_id or (track.db_source if track.db_source in ANIME_SONG_SOURCES else "")
    if wrong:
        track.db_rejected = sorted({*(track.db_rejected or []), wrong})
    _no_entry(session, track, "not_found", "Marked as wrong by you" if wrong else "No database entry")
    track.db_dirty = track.db_stale = True


def remove_entry(session: Session, track: Track) -> None:
    """"Remove DB Entry": like "Mark wrong DB Entry", but the entry is not marked as wrong: the song is unchecked
    again, and the next search may find the same entry."""
    _no_entry(session, track, "", "")


def forget_wrong_entries(session: Session, track: Track, entry_id: str | None = None) -> None:
    """"Forget wrong DB Entries": entries you marked as wrong (or only `entry_id`, from the song page) may be found
    again. Nothing else changes, but the last check no longer holds (it left them out): the Database state says
    "Search DB"."""
    kept = [e for e in (track.db_rejected or []) if entry_id is not None and e != entry_id]
    if kept != (track.db_rejected or []):
        track.db_rejected = kept
        track.db_dirty = track.db_stale = True
        session.add(track)


def might_be_found_now(session: Session, track: Track) -> bool:
    """Something changed that a new search could use (the file was downloaded, another source was chosen...): a
    song that is "Not in DB" goes back to "Search DB". Songs with an entry, and songs approved without one, are
    left alone."""
    if track.db_status != "not_found" or track.user_approved:
        return False
    track.db_dirty = track.db_stale = True
    session.add(track)
    return True


def remove_cover(session: Session, track: Track) -> None:
    track.cover_path = None
    track.cover_source = "none"
    search_log.close(track, "cover")
    track.updated_at = utcnow()
    session.add(track)


_LABELS = re.compile(r"\b(?:records?|music|entertainment|label|anime|crunchyroll|aniplex|sony|universal|avex|"
                     r"lantis|toho|warner|kadokawa|bandai|pony\s*canyon|flying\s*dog|nbcuniversal|funimation|"
                     r"vevo|channel|tv|official\s+ost|soundtracks?|lyrics?|nightcore|reupload|archive|series)\b", re.I)


def channel_artist(channel: str) -> str:
    """The uploading channel counts as an artist only when it can be confirmed to be one: a YouTube
    Music "X - Topic" channel, or an artist a music database knows (Deezer, exact name, real following).
    'ななひら / Nanahira' -> 'Nanahira'; 'UNIVERSAL MUSIC JAPAN' -> ''."""
    name = re.sub(r"\s*-\s*topic$", "", channel or "", flags=re.I).strip()
    topic = name != (channel or "").strip()
    name = re.sub(r"\s*(?:official(?:\s+(?:channel|youtube))?|公式(?:チャンネル)?|オフィシャル)\s*$", "", name, flags=re.I)
    if not name or _LABELS.search(name):
        return ""
    if topic:
        return name
    for piece in sorted({p.strip() for p in re.split(r"\s*[/／|｜]\s*", name) if p.strip()},
                        key=lambda p: (not aliases.is_latin(p), len(p))):
        try:
            if musicdb.deezer_artist_known(piece):
                return piece
        except Exception:  # noqa: BLE001 - unreachable / limit: not confirmed
            return ""
    return ""


# What a fan's re-upload says about itself: then its channel is not the song's producer
REUPLOAD_SIGNS = re.compile(
    r"\b(?:english|eng|romaji|romanized|spanish|german|french|indonesian|vietnamese)\s*(?:sub(?:bed|s|titles?)?|lyrics?)"
    r"|\bsub(?:bed|titled)\b|\bre-?source(?:ed)?\b|\bfrom\s+nico\s*nico\b|\bnico\s*sound\b"
    r"|\b(?:i\s+)?(?:do\s+not|don'?t)\s+own\b|\bnot\s+(?:my|mine)\b|\bno\s+copyright\s+infringement\b"
    r"|\ball\s+(?:rights|credits?)\s+(?:go|goes|belongs?)\b|\bcredits?\s+(?:go(?:es)?\s+)?to\b", re.I)


def channel_as_producer(channel: str, title: str, description: str = "") -> str:
    """The uploading channel as the producer of a song the video credits only to a voice synth: only when the
    video names the channel (title or description) and doesn't say it is a re-upload ('From nico nico!',
    'English subs', 'I don't own'). '' otherwise."""
    name = re.sub(r"\s*-\s*topic$", "", channel or "", flags=re.I).strip()
    if not name or _LABELS.search(name) or voices.is_voice(name):
        return ""
    text = f"{title}\n{(description or '')[:3000]}"
    if REUPLOAD_SIGNS.search(text):
        return ""
    return name if romaji.contained(name, text) else ""


def voice_producers(title: str, artists: list[str], src) -> list[str]:
    """Who made a song credited only to voices: VocaDB's producers, else the channel if the video names it as
    its own (channel_as_producer). [] if neither."""
    sung_by = [a for a in artists if voices.is_voice(a)]
    try:
        with http.step("producer"):
            found = vocadb.producers(title, sung_by, src.duration if src is not None else None)
    except Exception:  # noqa: BLE001 - VocaDB unreachable / limit: the channel rule alone
        found = []
    if found:
        return found
    channel = channel_as_producer(src.uploader or "", src.title or "", src.description or "") if src is not None else ""
    return [channel] if channel else []


def _credit_people_and_voices(session: Session, track: Track, src, video_voices: list[str],
                              c: musicdb.DbCandidate | None = None) -> None:
    """After a match: voices the video names are credited after the people; a song credited only to a voice
    gets its producer (voice_producers: VocaDB, or a channel that names itself); a confirmed artist channel is
    credited too ('ななひら / Nanahira' uploading Camellia's 'Petals'), unless it is one of the entry's artists
    under another name (`_entry_artist_named`: 'VK Blanka' is 'ビッケブランカ' = 'Vicke Blanka')."""
    if track.is_locked("artist"):
        return
    current = split_artists(track.artist)
    artists = voices.credit([*current, *video_voices])
    channel = (src.uploader or "") if src is not None else ""
    if channel and track.variant != "cover":
        known = [n for a in artists for n in [a, *aliases.names(session, "artist", a)]]
        if not any(romaji.same_name(n, channel, 85) or romaji.contained(n, channel) for n in known):
            confirmed = channel_artist(channel)
            if confirmed and not any(romaji.same_name(n, confirmed, 85) for n in known) \
                    and not _entry_artist_named(session, c, [channel.strip(), confirmed]):
                artists = voices.credit([*artists, confirmed])
    if artists and all(voices.is_voice(a) for a in artists) and track.variant != "cover":
        artists = voices.credit([*voice_producers(track.title, artists, src), *artists])
    value = join_artists(artists)
    if value and value != track.artist:
        set_field(session, track, "artist", value, origin="database")


def _entry_artist_named(session: Session, c: musicdb.DbCandidate | None, names: list[str]) -> bool:
    """Is one of `names` (a channel) another name of an artist of the entry, as MusicBrainz knows them? Then it is
    remembered as that artist's name. One MusicBrainz call per artist (cached); False when unreachable."""
    if c is None:
        return False
    for credited, artist_id in zip(c.artists, c.artist_ids):
        if not artist_id:
            continue
        try:
            known = musicdb.musicbrainz_artist_names(artist_id)
        except Exception:  # noqa: BLE001 - unreachable / limit: not confirmed
            return False
        same = next((n for n in names if any(aliases.key(n) == aliases.key(k) for k in known)), "")
        if same:
            library = aliases.canonical(session, "artist", credited) or credited
            aliases.add(session, "artist", library, [credited, same], "MusicBrainz")
            return True
    return False


def credit_producer(session: Session, track: Track, src) -> None:
    """A song that is in no database and credited only to voices: its producer from VocaDB or the channel."""
    if track.is_locked("artist") or track.is_hinted("artist") or track.variant == "cover":
        return
    artists = split_artists(track.artist)
    if not artists or not all(voices.is_voice(a) for a in artists):
        return
    found = voice_producers(track.title, artists, src)
    if found:
        set_field(session, track, "artist", join_artists(voices.credit([*found, *artists])), origin="database")


_SERIES_WORDS = re.compile(r"\b(?:series|anime|official|channel|project|tv)\b", re.IGNORECASE)


def _drop_series_artists(session: Session, track: Track, c: musicdb.DbCandidate) -> None:
    """An artist the database doesn't credit that is really the anime ('MONOGATARI Series' for a Koyomimonogatari
    song, parsed from the video title or channel) is dropped."""
    if track.is_locked("artist") or track.is_hinted("artist") or not track.series:
        return
    series_names = [romaji.fold(n) for n in aliases.names(session, "series", track.series)]
    credited = [*c.artists, *c.native_artists]
    keep = []
    for a in split_artists(track.artist):
        core = romaji.fold(_SERIES_WORDS.sub(" ", a))
        is_series = len(core) >= 4 and any(core in n for n in series_names)
        if is_series and not any(romaji.same_name(a, x, 85) for x in credited):
            continue
        keep.append(a)
    if keep and keep != split_artists(track.artist):
        set_field(session, track, "artist", join_artists(keep), origin="database")
