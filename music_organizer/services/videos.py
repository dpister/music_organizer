"""Is a song's video still there, and if not, which other source is the same recording?

- `check_video`: asks YouTube about one source (one yt-dlp call) and stores its state (sources/ytdlp.classify_error).
- `recover_from_archive`: a video that was gone before LibSync saw it gets its title, channel and length from the
  Wayback Machine (metadata/archive.py).
- `find_sources`: searches YouTube for other sources of the song and suggests the best three whose names, length and
  variant fit. Their sound is compared with the song's file (metadata/fingerprint.py) if it has one. You choose.
- `alternatives`: what the source window shows: the sources the song already has, then the suggestions.
Rules, states and actions: docs/sources.md.
"""
from __future__ import annotations

import os
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import yt_dlp
from sqlmodel import Session, select

from music_organizer.config import Config, local_dir
from music_organizer.db.models import AudioFile, Source, Track, Untracked, utcnow
from music_organizer.importers.youtube_playlist import snapshot_source
from music_organizer.metadata import archive, covers, http
from music_organizer.metadata.fingerprint import SAME_SOUND, fpcalc_path, raw_fingerprint, similarity
from music_organizer.metadata.romaji import contained
from music_organizer.metadata.title_parser import detect_variant
from music_organizer.services import jobs, replay
from music_organizer.services.library import absolute_path, audio_file_for, file_exists, names_source, preferred_source
from music_organizer.sources.ytdlp import (
    DEAD_STATES,
    VIDEO_STATES,
    best_audio,
    download,
    read_video,
    search,
    set_video_state,
    watch_url,
)

LENGTH_TOLERANCE = 3.0   # seconds: the same recording has the same length (a TV size or a longer MV cut doesn't)
SUGGESTIONS = 3          # sources a search suggests (and compares with the song's file), per song
SEARCH_RESULTS = 15
# Words that make a source something else than the song, unless the song (or its own video) says them too
OTHER_THING = ("cover", "live", "reaction", "8d", "slowed", "sped up", "nightcore", "karaoke", "instrumental",
               "off vocal", "piano", "remix", "lyrics prank", "tutorial", "guitar", "drum", "bass boosted",
               "1 hour", "10 hours", "loop", "mashup", "amv", "mmd", "fandub", "english ver", "dub ")
PLACEHOLDER_TITLE = "Unavailable video ("  # what an import names a song whose video it never saw


# ---------- is it still there ----------

def check_video(session: Session, src: Source, cfg: Config) -> str | None:
    """Ask YouTube about one source; store what it says. Returns the video state ("" = fine, gone, blocked, members,
    age) or None when YouTube gave no answer about the video (try again later: nothing changed)."""
    if src.platform != "youtube":
        return None
    info, state, reason = replay.online(("read video", src.url), lambda: read_video(src.url, cfg))
    if info is None and not state:
        return None
    if info:
        snapshot_source(src, info)  # (never yt-dlp's stub title)
        abr, codec = best_audio(info)
        if abr:
            src.best_abr, src.best_acodec = abr, codec
    set_video_state(src, state, reason)
    session.add(src)
    return src.video_state


def never_read(session: Session, track: Track) -> Source | None:
    """The song's own video if YouTube never said anything about it: a link from a file's tags, imported while YouTube
    didn't respond. The names are the file's until it is read."""
    src = names_source(session, track) if track.file_tags else None
    unread = src is not None and src.platform == "youtube" and not src.title and src.alive and not src.video_state
    return src if unread and not src.replacement else None


def read_never_read(session: Session, track: Track, cfg: Config, log: http.AskLog) -> None:
    """The start of a search: such a video is read now, so that the names come from it. No answer: noted in `log`, step
    "video" (the search is Incomplete)."""
    src = never_read(session, track)
    if src is None:
        return

    def ask() -> tuple[tuple[dict[str, Any] | None, str, str], str]:
        """(what YouTube says, why it didn't respond): both kept when the song runs again (replay)."""
        asked = http.AskLog()
        with http.asking(asked):
            said = read_video(src.url, cfg)
        return said, next((a.error for (_step, service), a in asked.asked.items() if service == "youtube" and a.error), "")
    try:
        (info, state, reason), error = replay.online(("read never read", src.url), ask)
    except http.ProviderDown as e:  # today's budget is used up
        log.note("youtube", http.error_words("youtube", e), "video")
        return
    answered = info is not None or state
    log.note("youtube", "" if answered else error or "an answer LibSync can't read", "video")
    if info:
        snapshot_source(src, info)
    if info or state:
        set_video_state(src, state, reason)
        session.add(src)


def unchecked(src: Source | None) -> bool:
    """YouTube was never asked about this video, or didn't respond: a link from a file's tags."""
    return src is not None and src.platform == "youtube" and src.last_checked is None and src.alive and not src.video_state


def video_label(src: Source | None) -> str:
    if src is None:
        return "No Video"
    if unchecked(src):
        return "Couldn't verify"
    if src.video_state in VIDEO_STATES:
        return VIDEO_STATES[src.video_state]
    return "Video" if src.alive else "Video gone"


ACCOUNT_CHECK_STAMP = "videos-checked.txt"  # in local_dir(): the day of the last check with the YouTube account


def account_check_due() -> bool:
    """Not checked with the YouTube account today yet (once a day, at app start or when the Import page opens)."""
    try:
        return (local_dir() / ACCOUNT_CHECK_STAMP).read_text(encoding="utf-8").strip() != date.today().isoformat()
    except OSError:
        return True


def check_with_account(session: Session, cfg: Config) -> list[str]:
    """Every source the library uses or keeps (not suggestions, not wrong ones), asked through the YouTube Data API: 50
    videos per unit, so the whole library costs a few units. Sees deleted, private, 18+ and (for `cfg.region()`, the
    country setting or this computer's) blocked videos, also those in no playlist; not members-only videos, so that
    state stays as it was (and "blocked" too while no country is known). Returns the songs whose video is newly
    gone. Raises youtube_account.AccountError (nothing changed). Commits nothing."""
    from music_organizer.sources import youtube_account  # noqa: PLC0415
    sources = list(session.exec(select(Source).where(Source.platform == "youtube", Source.suggested == False,  # noqa: E712
                                                     Source.rejected == False, Source.track_id != None)))  # noqa: E711, E712
    country = cfg.region()
    states = youtube_account.video_states(cfg, list(dict.fromkeys(s.external_id for s in sources)), country)
    unseen = ("members",) if country else ("members", "blocked")  # what the API can't tell: it may still be so
    newly_dead: list[str] = []
    for src in sources:
        state, reason = states.get(src.external_id, ("", ""))
        if state in DEAD_STATES and not src.alive:
            continue  # dead already: what it was found to be stays, with its reason
        if state not in DEAD_STATES and src.video_state in unseen:
            continue
        was_alive = src.alive
        set_video_state(src, state, reason)
        session.add(src)
        if was_alive and not src.alive:
            track = session.get(Track, src.track_id)
            if track is not None and track.preferred_source_id in (None, src.id):
                newly_dead.append(f"{track.artist} - {track.title}".strip(" -"))
    local_dir().mkdir(parents=True, exist_ok=True)
    (local_dir() / ACCOUNT_CHECK_STAMP).write_text(date.today().isoformat(), encoding="utf-8")
    return newly_dead


# ---------- a video LibSync never saw ----------

def is_placeholder(track: Track) -> bool:
    return track.title.startswith(PLACEHOLDER_TITLE)


def recover_from_archive(session: Session, src: Source) -> bool:
    """A dead source without a snapshot (gone before the import): its details from the Wayback Machine. True if
    something was found. The reason says where they come from."""
    if src.title or src.platform != "youtube":
        return False
    found = archive.lookup(src.external_id)
    if not found:
        src.unavailable_reason = _with_note(src.unavailable_reason, "the Wayback Machine has no copy that shows it")
        session.add(src)
        return False
    snapshot_source(src, found)
    src.unavailable_reason = _with_note(src.unavailable_reason, f"details from the Wayback Machine ({found['archived']})")
    session.add(src)
    return True


def _with_note(reason: str, note: str) -> str:
    base = reason.split(" · ")[0]
    return f"{base} · {note}" if base else note


# ---------- another source ----------

@dataclass
class Candidate:
    entry: dict[str, Any]
    score: float

    @property
    def video_id(self) -> str:
        return self.entry["id"]


def reference_length(session: Session, track: Track, cfg: Config) -> float | None:
    """The length the replacement must have: the song's file, else its video's (snapshot)."""
    f = audio_file_for(session, track.id)
    if f is not None and f.fingerprint and ":" in f.fingerprint:
        try:
            return float(f.fingerprint.split(":", 1)[0])
        except ValueError:
            pass
    src = names_source(session, track)
    return src.duration if src and src.duration else None


def search_queries(session: Session, track: Track) -> list[str]:
    """At most three searches: the song's names, its own video's title, the anime theme."""
    variant = track.variant if track.variant and track.variant != "original" else ""
    queries = []
    if not is_placeholder(track):
        queries.append(" ".join(p for p in (track.artist, track.title, variant.replace("_", " ")) if p))
    src = names_source(session, track)
    if src and src.title:
        queries.append(src.title)
    if track.series and track.theme and not is_placeholder(track):
        queries.append(f"{track.series} {track.theme} {track.title}")
    seen, out = set(), []
    for q in queries:
        key = q.casefold().strip()
        if key and key not in seen:
            seen.add(key)
            out.append(q.strip())
    return out[:3]


def judge(entry: dict[str, Any], track: Track, own_title: str, length: float | None) -> Candidate | None:
    """Can this search result be the song? None if not; else how well it fits (higher is better)."""
    title, channel = entry.get("title") or "", entry.get("channel") or entry.get("uploader") or ""
    if not title or title.lower() in ("[deleted video]", "[private video]"):
        return None
    if entry.get("availability") in ("private", "needs_auth", "subscriber_only", "premium_only"):
        return None
    duration = entry.get("duration")
    if length and duration and abs(float(duration) - length) > LENGTH_TOLERANCE:
        return None  # another cut (TV size, MV intro) or another song
    want = track.variant or "original"
    if detect_variant(title) != want:
        return None  # a nightcore song is only replaced by a nightcore source, and the other way round
    text = f"{title} {channel}"
    score = 0.0
    if track.title and not is_placeholder(track) and contained(track.title, text):
        score += 3
    for artist in (a.strip() for a in (track.artist or "").split(",")):
        if artist and contained(artist, text):
            score += 1.5
            break
    if own_title and contained(own_title, title, threshold=80):
        score += 2  # the same title as the song's own video
    if score == 0:
        return None
    said = f"{own_title} {track.title} {track.variant}".lower()
    for word in OTHER_THING:
        if word in title.lower() and word not in said:
            score -= 3
    if channel.endswith(" - Topic") or "official" in channel.lower():
        score += 1.5  # the label's or the artist's own source: lasts longest
    if length and duration:
        score += 1 - abs(float(duration) - length) / LENGTH_TOLERANCE
    if score <= 0:
        return None
    return Candidate(entry, score)


def fetch_audio(url: str, cfg: Config, folder: Path) -> Path:
    """The best audio of a source, as YouTube serves it (no conversion), into `folder`."""
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    download(url, cfg, format="bestaudio/best", outtmpl=str(folder / "%(id)s.%(ext)s"), noplaylist=True,
                     socket_timeout=10, retries=1,  # a stuck download holds up the others: give up soon
                     progress_hooks=[lambda _d: jobs.check_stop()])
    files = [p for p in folder.iterdir() if p.is_file() and not p.name.endswith(".part")]
    if not files:
        raise RuntimeError("no audio was downloaded")
    return files[0]


# ---- previews: the audio of a found source, played in the source window (YouTube refuses many embedded players,
# label sources above all). The audio downloaded for the sound comparison is kept for it. Deleted by the daily
# clean-up (services/cleanup.py): a day after the song got another video. ----


def preview_dir() -> Path:
    return local_dir() / "staging" / "previews"


def preview_file(video_id: str) -> Path | None:
    folder = preview_dir()
    if not folder.is_dir():
        return None
    return next((p for p in folder.glob(f"{video_id}.*") if p.is_file() and not p.name.endswith(".part")), None)


def _keep_preview(path: Any, video_id: str) -> None:
    """Move the audio downloaded for the comparison into the previews (instead of deleting it)."""
    path = Path(path)
    if not path.is_file():
        return
    folder = preview_dir()
    folder.mkdir(parents=True, exist_ok=True)
    try:
        _used(Path(shutil.move(str(path), str(folder / f"{video_id}{path.suffix}"))))
    except OSError:
        pass  # only a preview


def _used(path: Path) -> Path:
    """Its date says when it was needed last (services/cleanup.py)."""
    try:
        os.utime(path)
    except OSError:
        pass
    return path


def fetch_preview(src: Source, cfg: Config) -> Path:
    """The preview of a source: the kept one, else downloaded now (its best audio, no conversion). Being downloaded
    already (the window opened while it was fetched in the background): waits for that."""
    with _fetching.setdefault(src.external_id, threading.Lock()):
        found = preview_file(src.external_id)
        if found:
            return _used(found)
        staging = local_dir() / "staging" / f"preview-{src.external_id}"
        try:
            _keep_preview(fetch_audio(src.url, cfg, staging), src.external_id)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        found = preview_file(src.external_id)
    if not found:
        raise RuntimeError("no audio was downloaded")
    return found


_fetching: dict[str, threading.Lock] = {}  # one download per source: the window and the comparison share it


def without_thumbnail(sources: list[Source]) -> list[Source]:
    """The sources whose thumbnail isn't saved yet."""
    return [src for src in sources if src.alive and (urls := covers.source_thumbnails(src)) and covers.saved_thumbnail(urls) is None]


_thumbnails_tried: set[int] = set()  # sources (this run of the app): one that has none isn't asked for again and again


def thumbnails_wanted(sources: list[Source]) -> bool:
    """A source found before thumbnails were saved, or while cover images didn't respond."""
    return any(src.id not in _thumbnails_tried for src in without_thumbnail(sources))


def save_thumbnails(session: Session, sources: list[Source]) -> None:
    """The thumbnails of the sources found for a song, for when you choose one; those of sources no longer suggested go."""
    wanted = [covers.source_thumbnails(src) for src in without_thumbnail(sources)]
    suggested = session.exec(select(Source).where(Source.suggested == True, Source.rejected == False)).all()  # noqa: E712
    keep = [covers.source_thumbnails(src) for src in [*suggested, *sources]]
    _thumbnails_tried.update(src.id for src in sources)
    session.rollback()  # (only read: nothing is open while it goes online)
    for urls in wanted:
        covers.save_thumbnail(urls)
    covers.forget_thumbnails(keep)


def own_sound(session: Session, track: Track, cfg: Config) -> list[int] | None:
    """The fingerprint of the song's file; None without a file or fpcalc."""
    if not comparable(session, track, cfg):
        return None
    return raw_fingerprint(absolute_path(cfg, audio_file_for(session, track.id)), fpcalc_path(cfg.fpcalc_location))[1]


def comparable(session: Session, track: Track, cfg: Config) -> bool:
    """Can sources be compared with the song's file (it is there, and so is fpcalc)?"""
    return file_exists(cfg, audio_file_for(session, track.id)) and bool(fpcalc_path(cfg.fpcalc_location))


def uncompared(src: Source) -> bool:
    """A usable source neither compared with the song's file yet, nor tried in vain (sound_note says why)."""
    return src.alive and src.sound_match is None and not src.sound_note


def compare_sound(src: Source, cfg: Config, mine: list[int]) -> tuple[float | None, str]:
    """(how alike a source sounds to the song's file, why it couldn't be compared). Its audio is kept as preview."""
    try:
        theirs = raw_fingerprint(fetch_preview(src, cfg), fpcalc_path(cfg.fpcalc_location))[1]
        return round(similarity(mine, theirs), 3), ""
    except http.LimitReached:
        raise  # not this source's fault: compared another day
    except Exception as e:  # noqa: BLE001 - this one couldn't be compared; the others still can
        return None, f"{NOT_COMPARED}: {str(e)[:120]}"


NOT_COMPARED = "couldn't compare the sound"


def retry_failed(session: Session, sources: list[Source]) -> None:
    """Sources whose audio couldn't be fetched last time (a bad connection) are tried again."""
    for src in sources:
        if src.sound_match is None and src.sound_note:
            src.sound_note = ""
            session.add(src)


def find_sources(session: Session, track: Track, cfg: Config) -> str:
    """Search for other sources of the song; the best fits become suggestions. Nothing is used: you choose in the
    source window. Their sound is compared later (app.job_compare_sources). Returns what happened, in words."""
    own = names_source(session, track)
    own_title = own.title if own else ""
    length = reference_length(session, track, cfg)
    known = {s.external_id for s in session.exec(select(Source).where(Source.platform == "youtube"))}
    queries = search_queries(session, track)
    if not queries:
        return "nothing to search with: give the song a title first"
    candidates: dict[str, Candidate] = {}
    for query in queries:
        for entry in replay.online(("youtube search", query, SEARCH_RESULTS),
                                   lambda query=query: search(query, cfg, SEARCH_RESULTS)):
            if entry["id"] in known or entry["id"] in candidates:
                continue
            c = judge(entry, track, own_title, length)
            if c:
                candidates[c.video_id] = c
        if len(candidates) >= SUGGESTIONS:
            break
    best = sorted(candidates.values(), key=lambda c: -c.score)[:SUGGESTIONS]
    if not best:
        return f"no source with the same length{' and variant' if track.variant not in ('', 'original') else ''} found"
    found = [_add_suggestion(session, track, c) for c in best]
    session.commit()
    return f"{len(found)} possible source{'' if len(found) == 1 else 's'}"


def _add_suggestion(session: Session, track: Track, c: Candidate) -> Source:
    src = Source(track_id=track.id, platform="youtube", external_id=c.video_id, url=watch_url(c.video_id),
                 suggested=True, origin="search", last_checked=utcnow())
    snapshot_source(src, c.entry)
    session.add(src)
    session.flush()
    return src


def imported(src: Source) -> bool:
    """Did the source come with the import (not found by a search, not a link you added)? (Sources from before
    `origin` was recorded: a replacement wasn't imported.)"""
    return not src.origin and not src.suggested and not src.replacement


def own_video(session: Session, track: Track) -> Source | None:
    """The source the song came with: its first imported one (else its first that wasn't found by a search)."""
    sources = list(session.exec(select(Source).where(Source.track_id == track.id).order_by(Source.id)))
    return (next((s for s in sources if imported(s)), None)
            or next((s for s in sources if not s.suggested), None))


def reset_sources(session: Session, track: Track) -> None:
    """Reset Song, the video part: as just imported. The imported video is the song's video again; every source found or added since is forgotten (suggestions, wrong sources,
    replacements); the imported ones lose their "wrong" marks. A source that was the song's video stays known
    as the song's, unused, if it is in one of your YouTube playlists (forgotten, it would be listed as a new song) or if
    the song's file came from it."""
    own = own_video(session, track)
    if own is not None:
        own.rejected = False
        use_source(session, track, own)
        own.replacement = False
        session.add(own)
    keep = own.id if own is not None else None
    file_from = set(session.exec(select(AudioFile.source_id).where(AudioFile.track_id == track.id)))
    in_playlists = set(session.exec(select(Untracked.key).where(Untracked.kind == "video")))
    for src in session.exec(select(Source).where(Source.track_id == track.id)):
        if src.id == keep:
            continue
        listed = (src.id in file_from or src.platform == "youtube" and src.external_id in in_playlists) \
            and not src.rejected and not src.suggested
        if imported(src) or (own is not None and listed):
            src.rejected = src.replacement = False
            session.add(src)
            continue
        for f in session.exec(select(AudioFile).where(AudioFile.source_id == src.id)):
            f.source_id = keep  # the file stays (Reset Song never deletes it)
            session.add(f)
        session.delete(src)
    if own is None:
        track.preferred_source_id = None
        session.add(track)


def use_source(session: Session, track: Track, src: Source) -> bool:
    """Make a source the song's video. If the one it takes over from is gone or 18+, it is a replacement: it gives
    the audio and the playlist slot, the names stay the song's own video's. The other suggestions are discarded. (In
    the History as part of the action that does it.) False if it already was the song's video."""
    current = preferred_source(session, track)
    if current is not None and current.id == src.id:
        return False
    own = own_video(session, track)
    src.suggested = src.rejected = False
    src.replacement = bool(current is not None and (own is None or src.id != own.id)
                           and (current.replacement or not usable(current)))
    track.preferred_source_id = src.id
    session.add_all([src, track])
    for other in [src, *suggestions(session, track)]:  # their previews: a day from now
        if kept := preview_file(other.external_id):
            _used(kept)
    discard_suggestions(session, track, keep=src.id)
    return True


def discard_suggestions(session: Session, track: Track, keep: int | None = None) -> None:
    """The sources found for the song that you didn't choose (or reject) are forgotten: a new search may find them
    again. Rejected ones are kept, so they are never suggested again."""
    for s in session.exec(select(Source).where(Source.track_id == track.id, Source.suggested == True,  # noqa: E712
                                               Source.rejected == False)):  # noqa: E712
        if s.id != keep:
            session.delete(s)


def wrong_sources(session: Session, track: Track) -> list[Source]:
    """The sources marked as not this song: the song's own ("Mark wrong source") and found ones ("Find something
    else"). Never used or suggested again until forgotten."""
    return list(session.exec(select(Source).where(Source.track_id == track.id, Source.rejected == True)  # noqa: E712
                             .order_by(Source.id)))


def mark_wrong(session: Session, src: Source) -> None:
    """The source isn't this song: never used or suggested again until forgotten."""
    src.rejected, src.rejected_at = True, utcnow()
    session.add(src)


def last_skipped(session: Session, track: Track) -> Source | None:
    """The last source you said no to (Find something else): "Previous source" goes back to it. Not one that is gone."""
    return session.exec(select(Source).where(Source.track_id == track.id, Source.alive == True,  # noqa: E712
                                             Source.rejected == True)  # noqa: E712
                        .order_by(Source.rejected_at.desc(), Source.id.desc())).first()


def forget_wrong(session: Session, src: Source) -> None:
    """Take back a "wrong" mark: the source is back where it was (one of the song's own sources under Sources, a
    found one among the suggestions)."""
    src.rejected, src.rejected_at = False, None
    session.add(src)


def usable(src: Source) -> bool:
    """Can LibSync download this source as things are? Not when it is gone, blocked, members only or 18+."""
    return src.alive and src.video_state != "age"


def dead_now(session: Session, track: Track) -> bool:
    src = preferred_source(session, track)
    return src is not None and src.video_state in DEAD_STATES


def alternatives(session: Session, track: Track) -> list[Source]:
    """The other sources the song could use, in the order the source window shows them: the ones it already has (used
    before, imported, your links), then the suggestions. Never the one in use, a wrong source or one that is gone."""
    current = preferred_source(session, track)
    found = session.exec(select(Source).where(Source.track_id == track.id, Source.alive == True,  # noqa: E712
                                              Source.rejected == False)  # noqa: E712
                         .order_by(Source.suggested, Source.id))  # (a fixed order: the window goes back and forth)
    return [s for s in found if current is None or s.id != current.id]


def suggestions(session: Session, track: Track) -> list[Source]:
    return list(session.exec(select(Source).where(Source.track_id == track.id, Source.suggested == True,  # noqa: E712
                                                  Source.rejected == False)  # noqa: E712
                             .order_by(Source.sound_match.desc(), Source.id)))
