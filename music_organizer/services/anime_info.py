"""After a database check: which anime is the song from, which OP/ED is it, which season - and romaji names.

- enrich_anime: for songs in the Anime category, AnisongDB is asked "which anime has this song?" (by title, then
  by artist). That fills in the series and the Info field ("Season 2 OP1") even when the name came from a music
  database that knows nothing about anime (Deezer, AcoustID). Without an answer, the series we have is cleaned
  (AniList's official first-season name, season number into Info), and a soundtrack album names the anime.
- romanize: Japanese-script names of a confirmed song get their romaji spelling, from (in order) the alternative
  names we know, the anime song database, the YouTube title ("オトノケ(Otonoke)"), MusicBrainz artist aliases.
"""
from __future__ import annotations

import re

from sqlmodel import Session

from music_organizer.config import Config
from music_organizer.db.models import Track
from music_organizer.metadata import anime, http, musicdb, romaji
from music_organizer.metadata.artists import join_artists, split_artists
from music_organizer.services import aliases, automatic
from music_organizer.services.edits import set_field

ORIGIN = "database"  # fills from databases don't count as "changed since the last check"
_SOUNDTRACK = re.compile(r"\b(?:o\.?s\.?t\.?|(?:original\s+)?(?:motion\s+picture\s+)?sound\s*track|bgm|"
                         r"music\s+collection)\b|サウンドトラック|サントラ", re.IGNORECASE)


def _set(session: Session, track: Track, field: str, value: str) -> bool:
    if value and track.is_locked(field):
        automatic.found(track, field, value)
    return bool(value) and not track.is_locked(field) and set_field(session, track, field, value, origin=ORIGIN)


def soundtrack_series(album: str) -> str:
    """'Kiseijuu Sei no Kakuritsu Original Soundtrack' -> 'Kiseijuu Sei no Kakuritsu'; '' if not a soundtrack."""
    if not album or not _SOUNDTRACK.search(album):
        return ""
    name = re.split(r"\s*[(\[【「『]?\s*(?:" + _SOUNDTRACK.pattern + r")", album, maxsplit=1, flags=re.IGNORECASE)[0]
    name = re.sub(r"\b(?:tv\s*anime|anime|tvアニメ|テレビアニメ)\b", " ", name, flags=re.IGNORECASE)
    name = re.sub(r"(?:オリジナル|\boriginal\b)[・\s]*$", "", name.strip(" ・"), flags=re.IGNORECASE)  # '青の祓魔師 オリジナル・'
    return re.sub(r"\s+", " ", name).strip(" -:・『』「」\"'")


def _artist_names(session: Session, track: Track) -> list[str]:
    return [n for a in split_artists(track.artist) for n in aliases.names(session, "artist", a)]


@http.step("anime")
def enrich_anime(session: Session, track: Track, cfg: Config, src=None,
                 candidate: musicdb.DbCandidate | None = None) -> list[str]:
    """Fill in / clean series and Info for an anime song. Returns the changed fields."""
    if not cfg.anime_lookup or track.category != "Anime":
        _judge(track, cfg, candidate=candidate)
        return []
    before = {f: getattr(track, f) for f in ("series", "theme", "title", "artist")}
    kind, number, known_season, is_ost = anime.parse_theme_label(track.theme)
    entry_season = asked_season = None
    video_series = _video_series(session, track, cfg, src)  # 'Noragami Aragoto' (the library says 'Noragami')
    lang = cfg.anime_name_language
    titles = aliases.names(session, aliases.title_kind(track), track.title)
    if candidate is not None and candidate.title:  # the database's own title ('残酷な天使のテーゼ')
        titles.append(candidate.title)
    # 'Blumenkranz (dj-Jo remix)': the song it is a version of (searched first)
    bases = [b for b in (re.sub(r"\s*[(\[][^)\]]*\b(?:remix|mix|edit|ver\.?|version|cover)\b[^)\]]*[)\]]", "",
                                t, flags=re.IGNORECASE).strip() for t in titles) if b]
    titles = list(dict.fromkeys([*bases, *titles]))
    artists = _artist_names(session, track)
    text = f"{src.title} {src.uploader}" if src is not None else ""
    # Latin spellings written in the YouTube title can be searched with ('アゲイン' -> 'Again' isn't, 'Otonoke' is)
    titles += [x for x in (romaji.latin_in_text(t, text) for t in titles) if x]
    artists += [x for x in (romaji.latin_in_text(a, text) for a in artists) if x]
    trusted = track.db_status == "matched" or track.user_approved
    # a character song is listed under its voice actors, whom we don't credit
    singers = [*artists, *(candidate.performers if candidate is not None else [])]
    found = anime.find_song(titles, singers, track.series, kind, lang, number, known_season) \
        if (titles or singers) else None
    swapped = False
    if found is None and titles and artists:
        # 'Snow Halation - µ's': the video may write title and artist the other way round
        found = anime.find_song(artists, titles, track.series, kind, lang, number, known_season)
        swapped = found is not None
    series, series_id, names = "", None, {}
    if found and swapped and not trusted:
        # 『Chitty Chitty Bang Bang - QUEENDOM』: the anime database has the song the other way round. Its names
        # are the better guess (and the music databases are searched with them again).
        song = found.song_title if romaji.is_latin(found.song_title) else ""
        singer = next((n for group in found.artist_names for n in group if romaji.is_latin(n)), "") \
            or (found.artist if romaji.is_latin(found.artist) else "")
        if song and singer and not track.is_locked("title") and not track.is_locked("artist") \
                and not track.is_hinted("title") and not track.is_hinted("artist"):
            aliases.add(session, aliases.title_kind(track), song, [track.artist], found.provider, guess=True)
            _set(session, track, "title", song)
            _set(session, track, "artist", singer)
    if found:
        entry_season = found.season
        if found.series_id:  # AniList confirmed the anime: its name (never another database's spelling)
            series, series_id, names = found.series, found.series_id, found.series_names
        if found.kind:
            kind, number, is_ost = found.kind, found.number, False
        aliases.add(session, "series", found.series, found.series_aliases, found.provider)
        aliases.tie_series(session, found.series, found.series_id, found.season_names, found.season)
        if trusted:
            _romanize_from_theme(session, track, found)
    if not series_id:
        album_series = soundtrack_series(candidate.album) if candidate is not None else ""
        name = track.series or album_series  # 'Kiseijuu Sei no Kakuritsu Original Soundtrack'
        if name:
            library_id = _library_series_id(session, track, name)
            # Asked with the video's own spelling: 'Noragami Aragoto' is season 2, the library's 'Noragami' only
            # names the anime. If the spelling finds another anime than the song's, the library name decides.
            known_id = track.series_id or library_id
            info = anime.series_info(video_series, lang) if video_series else None
            if info is None or not info.anilist_id or (known_id and info.anilist_id != known_id):
                info = anime.series_info(name, lang, library_id)
            if info.anilist_id:
                series, series_id, names = info.name, info.anilist_id, info.names
                asked_season = info.season
                if not track.series:
                    is_ost = not kind
                aliases.add(session, "series", info.name, [name, *info.aliases], "AniList")
                aliases.tie_series(session, info.name, info.anilist_id, info.season_names, info.season)
            elif track.series and not track.is_locked("series") and not track.is_hinted("series") \
                    and anime.anilist_knows(track.series) is False:
                # The video's 'Artist - Title「X」': X is no anime (an album, a game): not a series
                set_field(session, track, "series", "", origin=ORIGIN)
    if series_id:
        series = common_series_name(session, series_id, names, series, src, lang)
        track.series_id = series_id
        session.add(track)
        if _set(session, track, "series", series):
            _same_name_everywhere(session, track, series_id, series)
        aliases.tie_series(session, track.series, series_id)  # the group of the name the song shows, too
    named_season = aliases.season_of_name(session, video_series) if video_series else None
    season = anime.season_from(entry_season, known_season, named_season, asked_season)
    _set(session, track, "theme", anime.theme_label(kind, number, season, is_ost))
    _judge(track, cfg, found, bool(series_id))
    return [f for f, v in before.items() if getattr(track, f) != v]


def _judge(track: Track, cfg: Config, found=None, known: bool = False,
           candidate: musicdb.DbCandidate | None = None) -> None:
    """Which of series and Info no database confirmed (Track.data_open, services/verified.py). found: the anime song
    database's entry; known: AniList knows the anime."""
    from music_organizer.services.matching import THEME_SOURCES  # noqa: PLC0415 - (it imports this module)
    out = {f: why for f, why in (track.data_open or {}).items() if f not in ("series", "theme")}
    if track.category == "Anime":
        if cfg.anime_lookup:
            listed = found is not None or track.name_source in THEME_SOURCES
            known = known or found is not None and romaji.same_name(found.series, track.series, 85)
            kind = anime.parse_theme_label(track.theme)[0]
            if track.series and not known:
                out["series"] = "no anime database knows it"
            if track.theme and kind and not listed:  # (the databases list openings, endings and insert songs only)
                out["theme"] = "no anime database lists this song"
            elif track.theme and not kind and not known:
                out["theme"] = "no anime database knows the series"
    else:
        why = "no game database is asked yet" if track.category == "Game" else "only the series of anime songs is looked up"
        # (a song from a file has its album as the series)
        album = candidate is not None and candidate.album and romaji.same_name(candidate.album, track.series, 85)
        out |= {f: why for f in ("series", "theme") if getattr(track, f) and not album}
    track.data_open = out


def _video_series(session: Session, track: Track, cfg: Config, src) -> str:
    """The series as the video writes it ('Noragami Aragoto'): it may say which season, the library name of the
    anime ('Noragami') doesn't. When it is a name of the song's series, or of no other anime we know (a group of
    its own, not tied to an anime: AniList, asked with it, says which anime it is)."""
    if src is None or not track.series:
        return ""
    from music_organizer.metadata.title_parser import ParseRules, parse_title  # noqa: PLC0415
    written = anime.clean_series_name(parse_title(src.title or "", src.uploader or "",
                                                  ParseRules(cfg.noise_words)).series)
    if not written or aliases.key(written) == aliases.key(track.series):
        return ""
    canon = aliases.canonical(session, "series", written)
    if canon is None or aliases.key(canon) == aliases.key(track.series):
        return written
    tied = {a.series_id for a in aliases._group(session, "series", canon)} - {None}
    return written if not tied or tied == {track.series_id} else ""


def _library_series_id(session: Session, track: Track, name: str) -> int | None:
    """A short, ambiguous name ('Kiseijuu') is resolved through another song of the library that already knows its
    anime: same series name, or a known alternative name of it."""
    from sqlmodel import select  # noqa: PLC0415
    names = {aliases.key(n) for n in aliases.names(session, "series", name)}
    short = romaji.fold(name)
    for other_series, other_id in session.exec(select(Track.series, Track.series_id).where(
            Track.series_id != None, Track.id != track.id)):  # noqa: E711
        others = aliases.names(session, "series", other_series)
        if aliases.key(other_series) in names or (len(short) >= 5 and any(
                romaji.fold(n).startswith(short) and re.match(rf"{re.escape(name.strip())}\b", n, re.I)
                for n in others)):
            return other_id
    return None


def common_series_name(session: Session, series_id: int, names: dict, fallback: str, src, language: str) -> str:
    """One name per anime, the more common one.
    1. Your choice on the Names page.
    2. Setting "common": the name the song videos of this anime in the library use (their titles are written by
       the community: "POP TEAM EPIC", "Tonikaku Kawaii"); a tie goes to the English name.
    3. Otherwise the language setting (romaji / English / native)."""
    from sqlmodel import select  # noqa: PLC0415

    from music_organizer.db.models import Source  # noqa: PLC0415
    for n in [*names.values(), fallback]:
        mine = aliases.canonical(session, "series", n, manual_only=True)
        if mine:
            return anime.title_case(mine)
    english, romaji_name = names.get("english", ""), names.get("romaji", "")
    if language != "common" or not english or not romaji_name or aliases.key(english) == aliases.key(romaji_name):
        return fallback
    texts = [t for t in session.exec(select(Source.title).join(Track, Track.id == Source.track_id)
                                     .where(Track.series_id == series_id)) if t]
    if src is not None and src.title:
        texts.append(src.title)
    votes = {n: sum(1 for t in texts if romaji.contained(n, t)) for n in (english, romaji_name)}
    return romaji_name if votes[romaji_name] > votes[english] else english


def _same_name_everywhere(session: Session, track: Track, series_id: int, name: str) -> None:
    """Every song of this anime gets the same name (except where you locked or hinted another)."""
    from sqlmodel import select  # noqa: PLC0415
    for other in session.exec(select(Track).where(Track.series_id == series_id, Track.id != track.id,
                                                  Track.series != name)):
        if not other.is_locked("series") and not other.is_hinted("series"):
            set_field(session, other, "series", name, origin=ORIGIN)


def _romanize_from_theme(session: Session, track: Track, found: anime.ThemeInfo) -> None:
    """The anime song database writes names in romaji: use them for Japanese-script names of this song."""
    if found.song_title and romaji.has_japanese(track.title) and romaji.is_latin(found.song_title) \
            and (found.title_match in ("exact", "loose") or romaji.same_name(track.title, found.song_title, 80)):
        aliases.add(session, aliases.title_kind(track), found.song_title, [track.title], found.provider,
                    guess=found.title_match != "exact")
        _set(session, track, "title", found.song_title)
    parts = split_artists(track.artist)
    new = list(parts)
    for i, part in enumerate(parts):
        if not romaji.has_japanese(part):
            continue
        for names in found.artist_names:
            if any(romaji.same_name(part, n, 85) for n in names) or part in names:
                latin = next((n for n in names if romaji.is_latin(n)), "")
                if latin:
                    aliases.add(session, "artist", latin, names, found.provider)
                    aliases.add(session, "artist", latin, [part], found.provider, guess=part not in names)
                    new[i] = latin
                break
    if new != parts:
        _set(session, track, "artist", join_artists(new))


@http.step("latin")
def romanize(session: Session, track: Track, src=None, candidate: musicdb.DbCandidate | None = None) -> list[str]:
    """Romaji first: Japanese-script title / artists of a confirmed song get their Latin spelling, if one is known
    anywhere (never a machine reading). Locked fields are left alone. Returns the changed fields."""
    changed = []
    text = f"{src.title} {src.uploader}" if src else ""  # not the description: full of other names and tags
    if not track.is_locked("artist") and not track.is_hinted("artist"):
        parts = split_artists(track.artist)
        ids = dict(zip(candidate.artists, candidate.artist_ids)) if candidate is not None else {}
        new = [_latin_artist(session, p, text, ids.get(p, "")) if romaji.has_japanese(p) else p for p in parts]
        if new != parts and _set(session, track, "artist", join_artists(new)):
            changed.append("artist")
    if romaji.has_japanese(track.title) and not track.is_locked("title") and not track.is_hinted("title"):
        # Romaji sources in order: your names (Names page), the Western stores (same recording), the
        # anime song database (enrich_anime), Latin text in the video title, other known spellings.
        title = track.title
        latin = aliases.canonical(session, aliases.title_kind(track), title, manual_only=True)
        latin = latin if latin and not romaji.has_japanese(latin) else ""
        source = "manual"
        if not latin:
            duration = (candidate.duration if candidate is not None else None) or (src.duration if src else None)
            latin, source = store_title(session, track, duration, text), "store"
        if not latin:
            latin, source = romaji.latin_in_text(title, text), "YouTube title"
        if not latin:
            latin = max((n for n in aliases.names(session, aliases.title_kind(track), title)
                         if romaji.is_latin(n) and romaji.same_name(n, title, 80)),
                        key=lambda n: romaji.similarity(n, title), default="")
        if latin:
            aliases.add(session, aliases.title_kind(track), latin, [title], source, guess=source != "manual")
            if _set(session, track, "title", latin):
                changed.append("title")
    return changed


def _store_searches(title: str) -> list:
    """iTunes US finds the Japanese title, Deezer the reading ('ラグトレイン' -> iTunes 'Lagtrain'; 'うっせぇわ' ->
    Deezer 'usseewa' -> 'Usseewa')."""
    return [(musicdb.itunes_search, title), (musicdb.deezer_search, romaji.reading(title)),
            (musicdb.deezer_search, title)]


STORE_SEARCHES = _store_searches  # tests replace this (no network)


def store_title(session: Session, track: Track, duration: float | None, video_text: str = "") -> str:
    """The Latin title a Western store (iTunes US, Deezer) uses for the same recording: same artist,
    same version, length within 2 s, and a title that reads like the Japanese one ('ラグトレイン' -> 'Lagtrain',
    'サイサキ' -> 'SAISAKI') or that the video writes next to it ('悲しみがとまらない I CAN'T STOP THE LONELINESS').
    Taken as the store writes it. '' if no store has it."""
    from music_organizer.services.matching import _base_title, clean_db_title  # noqa: PLC0415
    title = track.title
    artist_names = [n for a in split_artists(track.artist) for n in aliases.names(session, "artist", a)]
    latin_artist = next((n for n in artist_names if romaji.is_latin(n)), "")
    if not latin_artist:
        return ""
    for provider, query in STORE_SEARCHES(title):
        try:
            found = provider(query, latin_artist)
        except Exception as e:  # noqa: BLE001 - unreachable / limit: try the next store
            http.note_unusable(musicdb.SERVICE_OF.get(provider, "music database"), e)
            continue
        best: list[tuple[float, str]] = []
        for c in found:
            name = clean_db_title(c.title)
            if not name or romaji.has_japanese(name) or not romaji.is_latin(name):
                continue
            if musicdb.detect_variant(c.title) != track.variant:  # not the live / remix / karaoke version
                continue
            if not any(romaji.same_name(a, n, 85) for a in c.artists for n in artist_names):
                continue
            if duration and c.duration and abs(duration - c.duration) > 2:
                continue
            base = _base_title(name)
            score = romaji.similarity(base, title)
            if score >= 85 or (score >= 70 and romaji.consonants_alike(base, title)):
                best.append((score, name))
            elif romaji.contained(title, name) or romaji.contained(name, video_text):
                best.append((80, name))
        if best:
            return max(best)[1]
    return ""


def _latin_part(name: str) -> str:
    return " ".join(w for w in name.split() if not romaji.has_japanese(w))


def _known_inside(session: Session, name: str) -> str:
    """The Latin name of a known artist whose Japanese name is part of this one, with a title in front
    ('酸欠少女さユり' = 'Sanketsu-girl' + 'さユり' -> 'Sayuri'). '' if none (or several)."""
    from sqlmodel import select  # noqa: PLC0415

    from music_organizer.db.models import Alias  # noqa: PLC0415
    k = aliases.key(name)
    found = {a.canonical for a in session.exec(select(Alias).where(Alias.kind == "artist"))
             if romaji.has_japanese(a.name) and len(aliases.key(a.name)) >= 3 and aliases.key(a.name) != k
             and k.endswith(aliases.key(a.name)) and romaji.is_latin(a.canonical)}
    return found.pop() if len(found) == 1 else ""


def _latin_artist(session: Session, name: str, text: str, mb_id: str = "") -> str:
    pair = re.fullmatch(r"(?P<native>[^()（）]+?)\s*[(（](?P<latin>[^()（）]+)[)）]", name.strip())
    if pair and romaji.has_japanese(pair.group("native")) and not re.search(r"[A-Za-z]", pair.group("native")) \
            and romaji.is_latin(pair.group("latin")):
        # '美波 (Minami)': the name, with its Latin spelling in brackets
        latin = pair.group("latin").strip()
        aliases.add(session, "artist", latin, [name, pair.group("native").strip()], "database")
        return latin
    if re.search(r"[A-Za-z]", name):
        # A mixed name ('deadman 死人') stays as it is, unless a pure-Latin name of the same artist is known
        # ('deadman'): only that one may replace it, never a different name.
        part = romaji.fold(_latin_part(name))
        known = [n for n in aliases.names(session, "artist", name) if romaji.is_latin(n) and not romaji.has_japanese(n)]
        return next((n for n in known if part and romaji.fold(n) == part), name)
    # The known Latin spelling closest to this one ('TK from 凛として時雨' -> 'TK from Ling tosite sigure', not 'TK')
    known = max((n for n in aliases.names(session, "artist", name) if romaji.is_latin(n)),
                key=lambda n: romaji.similarity(n, name), default="")
    if known:
        return known
    contained = _known_inside(session, name)  # '酸欠少女さユり' contains 'さユり' (Sayuri)
    if contained:
        aliases.add(session, "artist", contained, [name], "library", guess=True)
        return contained
    latin = romaji.nice_case(romaji.latin_in_text(name, text)) if text else ""
    source = "YouTube title"
    if not latin:
        try:
            latin = romaji.nice_case(musicdb.musicbrainz_artist_latin(name, mb_id))
        except Exception as e:  # noqa: BLE001 - unreachable / limit: keep the Japanese name
            http.note_unusable("musicbrainz", e)
            latin = ""
        source = "MusicBrainz"
    if latin:
        aliases.add(session, "artist", latin, [name], source, guess=source == "YouTube title")
        return latin
    return name
