"""An action with YouTube ticked: first your YouTube playlists, then LibSync (docs/youtube-account.md, Order).

One YouTubeFirst per job, `song()` per song. What YouTube doesn't do leaves the song as it is in LibSync, so the two never
disagree because of an action. Only a song in several playlists can be half done: `partly` names it, its History has the steps.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sqlmodel import Session, select

from music_organizer.config import Config
from music_organizer.db.models import Playlist, Track
from music_organizer.db.session import get_engine
from music_organizer.services import connection, history, jobs, outages, sign_in, untracked
from music_organizer.sources import youtube_account


class Refused(RuntimeError):
    """Why the action isn't possible any more (the song changed since you clicked)."""


@dataclass(frozen=True)
class Step:
    """A video into a YouTube playlist (add) or out of it. position: where it goes in (None: at the end); place_of: at the
    place of the first of these videos instead."""
    playlist_id: int
    video_id: str
    add: bool
    position: int | None = None
    place_of: tuple[str, ...] = ()


Plan = Callable[[Session, Track], "list[Step] | None"]
Change = Callable[[Session, Track, Callable[..., None]], None]


class YouTubeFirst:
    def __init__(self, ctx: jobs.JobContext, cfg: Config):
        self.ctx, self.cfg = ctx, cfg
        self.done = 0  # songs
        self.added = self.removed = 0  # videos, on YouTube
        self.theirs: list[str] = []  # playlists of another channel, left alone
        self.failed: dict[str, list[str]] = {}  # why -> the songs that stay as they are
        self.partly: list[str] = []  # songs YouTube changed only some playlists for
        self.cancelled = False  # the sign-in ended and you didn't sign in again, or no internet connection: the job ends
        self._several = False  # songs
        self._online = ""  # the _stop that a missing internet connection doesn't explain (looked at once)
        self._sent: tuple[Step, int | None] | None = None  # a change whose answer got lost, with its position: maybe done
        self._left = 0  # songs not done, with the one under way
        self._started = False
        self._stop = ""  # why YouTube would refuse everything else too
        self._refused: dict[int, str] = {}  # playlist -> why YouTube doesn't let it be changed
        self._places: dict[int, tuple[int, dict]] = {}  # playlist -> (untracked.playlist_uses, what is in it)

    def song(self, track_id: int, key: str, plan: Plan, change: Change, batch: str = "", label: str = "",
             at: tuple[int, int] | None = None) -> bool:
        """One song. plan(s, track): the steps on YouTube, from how things are now (None: nothing to do any more; raises
        Refused). change(s, track, note): the change in LibSync, only when all steps are done; note() inside its
        history.action (or note(entry id)) puts the steps into that entry. key, batch, label: of the History entry of
        a half done song. at: (songs before it, all songs) for the progress. True: done."""
        with Session(get_engine()) as s:
            track = s.get(Track, track_id)
            if track is None:
                return False
            title = track.title
            try:
                steps = plan(s, track)
            except Refused as e:
                self._fail(title, str(e))
                return False
        self._sent = None
        if at is not None:
            self._several = at[1] > 1
            self.ctx.progress(*at, title)
            self._left = at[1] - at[0]
        if steps is None:
            return False
        made: list[dict] = []
        try:
            why, undone, theirs = self._all_steps(steps, made)
        except jobs.JobCancelled:
            self._keep(track_id, key, batch, label, made)
            raise
        if why:
            if made:
                self._keep(track_id, key, batch, label, [*made, *undone])
                self.partly.append(f"“{title}”: changed in {self._names(made)}, not in {self._names(undone)} ({why})")
            elif not self.cancelled:  # (cancelled: the job says how many are left)
                self._fail(title, why)
            return False
        self.theirs += theirs
        try:
            with Session(get_engine()) as s:
                track = s.get(Track, track_id)
                if track is None:
                    return False
                change(s, track, lambda entry=None: self._note(s, track_id, made, entry))
                s.commit()
        except (Refused, history.UndoError) as e:  # changed by you while YouTube was asked
            self._keep(track_id, key, batch, label, made)
            if made:
                self.partly.append(f"“{title}”: changed in {self._names(made)}, not in LibSync ({e})")
            else:
                self._fail(title, str(e))
            return False
        except Exception:
            self._keep(track_id, key, batch, label, made)
            raise
        self.done += 1
        return True

    def _fail(self, title: str, why: str) -> None:
        self.failed.setdefault(why, []).append(title)

    def _all_steps(self, steps: list[Step], made: list[dict]) -> tuple[str, list[dict], list[str]]:
        """The song's steps in your playlists. (why YouTube didn't do them, the one it didn't do, playlists left alone).
        No internet connection: a job of several songs waits, then the steps start over, the playlists read again.
        The sign-in ends in between: you are asked, then the steps start over; what is done already stays as it is."""
        while True:
            mine, theirs = self._mine(steps)
            if self.cancelled:
                return self._stop, [_row(steps[0], None, self._stop)], theirs
            if not mine:
                return "", [], theirs
            why = self._stop or next((self._refused[x.playlist_id] for x in mine if x.playlist_id in self._refused), "")
            if why:
                if self._connection_back():
                    continue
                return why, [_row(mine[0], None, why)], theirs
            why, undone = self._on_youtube(mine, made)
            if not why:
                return "", [], theirs
            if self._connection_back():
                continue
            if self.cancelled or not sign_in.ended(self.cfg) or not self._signed_in_again():
                return why, [undone], theirs

    def _connection_back(self) -> bool:
        """_stop came from a missing internet connection, and it is back now (outages.connection_back)."""
        if not self._several or self._stop in ("", self._online, youtube_account.LIMIT_USED_UP) or sign_in.ended(self.cfg):
            return False
        if not connection.offline(sure=True):
            self._online = self._stop
            return False
        if not outages.connection_back(self.ctx, self._left):
            self.cancelled = True
            return False
        self._started, self._stop = False, ""
        self._places.clear()
        return True

    def _signed_in_again(self) -> bool:
        """The sign-in has ended: the sign-in window (services/sign_in.py). It may be another channel now."""
        if not sign_in.ask(self.ctx, self.cfg, self._left):
            self.cancelled = True
            return False
        self._started, self._stop = False, ""
        self._refused.clear()
        self._places.clear()
        return True

    def _start(self) -> None:
        """Before the first change: a new access token (it lasts about an hour, and tells whether the sign-in still
        works) and whose playlists they are. One song without an internet connection: jobs.JobRefused."""
        if self._started:
            return
        self._started = True
        if not self._several:
            connection.require()
        with Session(get_engine()) as s:
            links = list(s.exec(select(Playlist.origin_url).where(Playlist.origin_url != "")))
        while True:
            try:
                who = youtube_account.refresh_account(self.cfg, links, new_token=True)
                self._stop = who.get("unchecked") or who.get("problem") or ""
            except youtube_account.AccountError as e:
                self._stop = str(e)
            if not self._stop or not sign_in.ended(self.cfg) or not self._signed_in_again():
                return
            self._started = True

    def _mine(self, steps: list[Step]) -> tuple[list[Step], list[str]]:
        """(the steps in your playlists, the names of those of another channel)."""
        if not steps:
            return [], []
        self._start()
        mine, theirs = [], []
        with Session(get_engine()) as s:
            for step in steps:
                pl = s.get(Playlist, step.playlist_id)
                if pl is None or pl.only_here:
                    continue  # no longer linked to YouTube, or the link is invalid
                if youtube_account.of_another_channel(self.cfg, pl.origin_url):
                    theirs.append(pl.name)
                else:
                    mine.append(step)
        return mine, theirs

    def _on_youtube(self, steps: list[Step], made: list[dict]) -> tuple[str, dict]:
        """The steps, each noted in `made` when it changed something. (why YouTube didn't do one, that one); ("", {}): all
        done. Every playlist is read before the first is changed: what fails there leaves all of them as they are."""
        ids = list(dict.fromkeys(step.playlist_id for step in steps))
        now = steps[0]
        try:
            with untracked.playlist_lock(*ids):
                for now in steps:
                    self._read(now.playlist_id)
                for now in steps:
                    if not now.add and self._places[now.playlist_id][1].get(now.video_id) == []:
                        del self._places[now.playlist_id]  # put in by this job: its place isn't known yet
                        self._read(now.playlist_id)
                    here = self._places[now.playlist_id][1]
                    had = now.video_id in here
                    position = now.position
                    if now.place_of:
                        position = min((p for v in now.place_of for _id, p in here.get(v, [])), default=None)
                    elif not now.add:
                        position = min((p for _id, p in here.get(now.video_id, [])), default=None)
                    lost = self._sent is not None and self._sent[0] == now and had == now.add  # done, only its answer got lost
                    if lost:
                        position = self._sent[1]
                    with Session(get_engine()) as s:
                        pl = s.get(Playlist, now.playlist_id)
                        if pl is None:
                            continue
                        self._sent = now, position
                        untracked.change_on_youtube(s, self.cfg, pl, now.video_id, now.add, here, position if now.add else None)
                    self._sent = None
                    if had != now.add or lost:
                        made.append(_row(now, position))
                        self.added += now.add
                        self.removed += not now.add
        except youtube_account.AccountError as e:
            for pid in ids:
                self._places.pop(pid, None)  # (what is in them now isn't sure)
            if e.refused:
                self._sent = None
            else:
                self._stop = str(e)
                return str(e), _row(now, None, str(e))
            why = f"{self._names([_row(now, None)])}: {e}"
            if e.reason != "videoNotFound":  # (that is about the video, not the playlist)
                self._refused[now.playlist_id] = why
            return (str(e) if made else why), _row(now, None, str(e))
        return "", {}

    def _read(self, playlist_id: int) -> None:
        """What is in the YouTube playlist, under its lock: kept from song to song until another change takes the lock."""
        uses, kept = untracked.playlist_uses(playlist_id), self._places.get(playlist_id)
        if kept is not None and kept[0] in (uses, uses - 1):
            self._places[playlist_id] = (uses, kept[1])
            return
        with Session(get_engine()) as s:
            pl = s.get(Playlist, playlist_id)
            url = pl.origin_url if pl is not None else ""
        self._places[playlist_id] = (uses, youtube_account.playlist_places(self.cfg, url) if url else {})

    def _names(self, rows: list[dict]) -> str:
        with Session(get_engine()) as s:
            found = [s.get(Playlist, pid) for pid in dict.fromkeys(r["playlist_id"] for r in rows)]
        return ", ".join(f"“{pl.name}”" for pl in found if pl is not None) or "a deleted playlist"

    @staticmethod
    def _note(s: Session, track_id: int, rows: list[dict], entry: int | None = None) -> None:
        for r in rows:
            history.youtube_step(s, track_id, r["playlist_id"], r["video_id"], r["op"], r["position"], r["error"],
                                 action_id=entry)

    def _keep(self, track_id: int, key: str, batch: str, label: str, made: list[dict]) -> None:
        """A half done song: what YouTube did is in its History."""
        if not made:
            return
        with Session(get_engine()) as s:
            if (track := s.get(Track, track_id)) is not None:
                with history.action(s, track, key, batch=batch, label=label):
                    self._note(s, track_id, made)
                s.commit()


def _row(step: Step, position: int | None, error: str = "") -> dict:
    return {"playlist_id": step.playlist_id, "video_id": step.video_id, "op": "insert" if step.add else "remove",
            "position": position, "error": error}
