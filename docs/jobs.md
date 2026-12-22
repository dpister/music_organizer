# Background jobs

`services/jobs.py`: two daemon worker threads (lanes), each with its own queue, progress stored in SQLite (`Job`).
Long work always runs here.
- **Long lane:** the jobs one after another, as they come.
- **Quick lane:** a job of one song (`submit_tracks` with one id: a search, a download, a video check) and
  `QUICK_KINDS` (the playlist export, notices). They don't wait hours behind a bulk check.
- Two jobs never work on the same song at once: `track_scope` waits while the other lane is on that song.
- `EXCLUSIVE` kinds (moving the library, renaming every file) start when the other lane is idle; nothing starts
  beside them.

## Writing a job
- `jobs.submit(kind, label, fn, *args, quiet=False)`; `quiet` = not in the jobs panel (checks LibSync starts itself).
- Song jobs: `jobs.submit_tracks` + `track_scope`, so rows show "Checking…" and refresh until done; songs not reached
  stop showing it when the job ends.
- Call `ctx.progress()` at the start of each song, make the online calls before renaming files, commit per song.
- A song job that goes online runs each song in a **replay unit** (`app.for_song`, below); a button that changes one
  song and may go online, too (`app.song_change`).
- **Stopping:** `ctx.progress()`, `track_scope()` and waits (`jobs.sleep`, used by `metadata/http.py`; `check_stop`,
  also yt-dlp's progress hooks) raise `JobCancelled` when the job was cancelled or the app is closing. It is a
  `BaseException`: `except Exception` doesn't catch it. The song it was on is not committed.
- Tests: the `env` fixture waits for the workers (`jobs.wait_idle`) before leaving a test's database; a job must never
  run in the next test.

## Behaviour
- The log has a line per song with its online calls per service (`app.for_song`, `http.counting`), and one per job
  with the totals and the calls per song: what part 3 of [plans/performance.md](plans/performance.md) is measured with.
- ✕ Stop (`jobs.cancel`): the running job stops after the song it is on (that song stays as it was before; earlier
  songs keep their result) with "Stopped after N of M songs"; a queued job never starts. Quit and Restart stop it the
  same way (`jobs.request_stop`).
- A finished job leaves the panel after 2 min, a failed or stopped one after 10 (`SHOWN_AFTER_DONE` / `_PROBLEM`);
  Dismiss / *Clear finished jobs* remove them at once.
- Jobs interrupted by the last shutdown are marked failed at the next start.
- Panel shown or hidden by the navbar button (remembered in `localStorage`, `html.jobs-off`; never chosen: hidden below
  1440 px); hidden, a red dot shows a running job.

## Replay units: no write lock while online
`services/replay.py`. SQLite has one write lock for the whole database: a session takes it with its first write (a
flush) and keeps it until commit. A song whose work goes online in between would hold it for seconds, and every other
write (an edit, Undo, the jobs panel) waits, and fails after 30 s.

- `replay.unit(fn)` runs `fn(session)` (which commits at its end) as it is. An online call (`http.get_bytes`, and the
  yt-dlp reads and the audio fingerprint through `replay.online` / `replay.remember`) made while the thread holds no
  write is made, and its answer (or its error) is kept for the unit. One made while it holds a write stops the run
  (`NeedOnline`, a `BaseException`): the session is closed, which releases the lock, the call is made with no
  transaction open, and the song runs again from the start. Kept answers come back at once, so the last run is local
  work only (a few ms) and commits.
- An edit made meanwhile is read by the next run: it is never lost, and the song isn't skipped. The song's cells stay
  editable while a job works on it; only its Undo / redo are refused (`history.undo_problem`). One window is left: an
  edit saved in the very milliseconds of the last run can lose its value to the job's (last write wins, per field; the
  lock or hint stays). Accepted: typing it again fixes it.
- A run can be thrown away, so it must not count or collect in the job's own lists (it returns its result, the job
  adds it up), must not commit before its last online call, and must not call `ctx.progress()` with a write open (that
  writes in another session and would wait for its own lock). `app.for_song(ctx, done, total, track_id, work)` does the
  rest: loads the song, shows progress, commits, returns `work`'s result (None: the song is gone).
- Files a run writes through `replay.keep_for_run` (covers: `covers.save_cover`) are put back when the run is thrown
  away; the History reads the cover on disk, so a committed run's entry has the right "before".
- After `MAX_RUNS` (60) the song is done holding the lock, with a warning in the log (it kept asking new questions).
- Not replayed: downloads (yt-dlp downloads first, writes after), `job_compare_uploads` (short sessions), YouTube
  changes (commit after each step), imports (`import_entry` asks the anime databases and fetches the thumbnail before
  it writes; each video is committed).
- **The guard:** `http.acquire` / `get_bytes` call `replay.guard()`: outside a unit, an online call while the thread
  holds a write is logged once per place (with the stack); in tests it raises `OnlineWhileWriting`
  (`tests/conftest.py`). Tests replace providers above `http.py`; `tests/test_replay.py` replaces `http._fetch`, so its
  answers go through the real kept answers and guard.
