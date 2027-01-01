# Replay units: no write lock while online

`services/replay.py`. SQLite has one write lock, taken by a session's first flush and held until commit. A song whose
work went online in between would hold it for seconds; every other write (edit, Undo, jobs panel) waits, and fails
after 30 s.

## How a unit runs
- `replay.unit(fn)` runs `fn(session)`, which commits at its end. An online call (`http.get_bytes`; yt-dlp reads and
  the fingerprint via `replay.online` / `replay.remember`) with no write open is made and its answer (or error) kept
  for the unit. With a write open it raises `NeedOnline` (a `BaseException`): the session closes (lock released), the
  call is made, the song runs again from the start. Kept answers return at once, so the last run is local work only
  (a few ms) and commits.
- A search that misses an answer throws its last run away too (`collector.SongWaits`); `seen` gives the next unit its answers ([collector.md](collector.md)).
- After `MAX_RUNS` (60) the song runs holding the lock, with a warning in the log.
- `app.for_song(ctx, done, total, track_id, work)` (jobs) / `app.song_change` (buttons): load the song, show progress,
  commit, return `work`'s result (None: the song is gone).

## Rules for a run (it can be thrown away)
- Return the result; never count or collect in the job's own lists.
- No commit before the last online call; no `ctx.progress()` with a write open (another session: it would wait for
  its own lock).
- Files only through `replay.keep_for_run` (covers: `covers.save_cover`): put back when the run is thrown away, so the
  History snapshot (read from disk) of the committed run has the right "before".
- No scan of the whole library per name: local work repeats for every new online call (artist lookups use an index:
  [matching.md](matching.md)).

## Edits meanwhile
- Read by the next run: never lost, the song isn't skipped. Cells stay editable (greying out would protect nothing and
  block songs a queued job reaches later; decided 2026-12-22); Undo / redo of the song are refused
  (`history.undo_problem`).
- Accepted: an edit saved within the last run's few ms can lose its value to the job's (last write wins per field; the
  lock or hint stays). Typing it again fixes it.

## Not replayed
Downloads (download first, write after), `job_compare_sources` (short sessions), YouTube changes (commit after each
step, LibSync after the last: `youtube_first.py`), imports (`import_entry` goes online before it writes; each video committed).

## The guard
`http.acquire` / `get_bytes` call `replay.guard()`: outside a unit, an online call with a write open is logged once per
place (with the stack); tests raise `OnlineWhileWriting` (`tests/conftest.py`). Tests replace providers above
`http.py`; `tests/test_replay.py` replaces `http._fetch`, so it goes through the real kept answers and guard.
