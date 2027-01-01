"""What an action would cost of the day's YouTube Data API units, before it starts (docs/youtube-account.md, Units).

An estimate from what the last check found in the playlists: a video added or removed is CHANGE units, reading a playlist
READ per 50 videos.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from math import ceil

from sqlmodel import Session, select

from music_organizer.db.models import Playlist, Untracked
from music_organizer.metadata import http
from music_organizer.services.youtube_first import Step
from music_organizer.sources.youtube_account import CHANGE, READ

START = 2 * READ  # the channel and the owners of the playlists (youtube_account.refresh_account)


@dataclass(frozen=True)
class Estimate:
    units: int   # for all of them
    songs: int   # those that change something on YouTube
    enough: int  # how many of these the units left today are enough for, in their order
    left: int    # units left today


def places(session: Session) -> dict[str, list[int]]:
    """{video id: the YouTube playlists that have it}, as the last check found them."""
    return {key: list(ids or []) for key, ids in
            session.exec(select(Untracked.key, Untracked.playlist_ids).where(Untracked.kind == "video"))}


def changes(steps: Iterable[Step], there: dict[str, list[int]]) -> dict[int, int]:
    """{playlist: how many videos are added or removed}: only what isn't so yet (there: places)."""
    out: dict[int, int] = {}
    for step in steps:
        if step.add != (step.playlist_id in there.get(step.video_id, ())):
            out[step.playlist_id] = out.get(step.playlist_id, 0) + 1
    return out


def estimate(songs: list[dict[int, int]], playlists: dict[int, Playlist], read_each: bool = False) -> Estimate:
    """songs: `changes` of each. playlists: those that can be changed, others cost nothing. read_each: the job reads a
    playlist again for every song (Replace Video on YouTube), else once."""
    left, read, spent, n, enough = http.left_today("youtube_api") or 0, set(), START, 0, 0
    for song in songs:
        mine = {pid: count for pid, count in song.items() if pid in playlists and count}
        if not mine:
            continue
        n += 1
        for pid, count in mine.items():
            spent += CHANGE * count
            if read_each or pid not in read:
                spent += READ * max(1, ceil((playlists[pid].video_count or 0) / 50))
                read.add(pid)
        enough += spent <= left
    return Estimate(spent if n else 0, n, enough, left)
