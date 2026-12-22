# Short write transactions: a plan (not built)

Written 2026-12-22. Open point "Database lock" in [review/open-points.md](../review/open-points.md); History review 2.7.

## The problem
SQLite has one write lock for the whole database. A job takes it with its first write (an `UPDATE` sent by a flush) and
keeps it until `commit()`. A database check per song (`app.run_check`) does this:
1. `start_from_video` puts the names back to the video. These are in-memory writes, flushed by the next query.
   `detect()` also writes alternative names (`aliases.add`, `aliases.tie_series`) and may ask the anime databases.
2. `check_track` asks Deezer, iTunes, MusicBrainz, AcoustID and the anime databases. Each call can take seconds;
   with rate limits and retries, a song can take much longer.
3. The cover may be downloaded (`apply_cover`).
4. `commit()` per song.

From step 1 to step 4 the lock is held. Meanwhile, any write in the app waits: an edit, Undo, a playlist change, an
import, another job. It fails after 30 s ("database is locked"). Today, Undo is refused while a job works on the
song. Edits are not refused; they just wait.

## The goal
- **Nothing holds the write lock while it waits for the network.** A write transaction lasts milliseconds.
- **An edit made while a song is checked is not lost.** The check notices it and starts over (or skips that song).
- The History stays one entry per action, and Undo works as now.

## Design: read, go online, write
Each song job that goes online is split into three steps:

1. **Read.** Load what the work needs into plain data: names with their marks, the video's title, channel and
   description, wrong entries, the file's path and fingerprint, playlist default category. Note the song's
   `version` (new column, below). No writes. Then end the transaction (`session.commit()` on a clean session, or
   `rollback()`), so no snapshot is kept open either.
2. **Online.** Pure functions on that data: detection, the database searches, the anime lookups, fetching the cover
   image into memory. The result is a plan: values to set (with their origins), the entry, notes, the Data state,
   alternative names to learn, cover bytes. Reads from the database are fine here (WAL readers never block a
   writer), but **no writes and no flushes**.
3. **Write.** One short transaction: load the song again, compare its `version`.
   - Unchanged: apply the plan inside `history.action(...)`, through `set_field` / `aliases.add` as now, then commit.
   - Changed (you edited it, or another job did): drop the plan and do the song again from step 1, at most twice.
     Then give up for this song, and the job's message says so ("1 song changed while it was checked: search it
     again").
   - The plan says "databases unreachable": write nothing (only `db_status = unavailable` if that is wanted). That
     replaces the 12-field save and restore in `run_check` (code review 4.5).

### The version column
`Track.version: int`, raised by every write to the song: `set_field`, the history `Recording.finish`, and the
places that set track columns directly. SQLAlchemy can do it (`__mapper_args__ = {"version_id_col": ...}`): an
`UPDATE` of a stale row then raises `StaleDataError`. That is the safety net. The explicit compare in step 3 is the
normal path.

### What needs to change before that works
- **`detect()` must not write** (code review 4.2). It returns what it learned (`Detection.learned` already holds it);
  the write step stores it. The import does the same at its own write.
- **`check_track` must not write.** It sets track attributes as it goes, and keeps a doubt and the like. The
  restructure into stages (code review 4.1) is the natural moment: each stage returns a `MatchResult`, and the plan
  is built from the winner. Until then, a stopgap: run steps 1–2 under `session.no_autoflush` on a detached copy of
  the song (`make_transient` / a plain dataclass), and apply the copy's columns in step 3.
- **Covers:** `apply_cover` downloads and saves at once. Split it: fetch in step 2 (bytes), save in step 3.

## Which jobs go online while writing (to audit)
| Job | Online part | Writes before it |
|---|---|---|
| `job_check_db` (Search Databases, Use found, Add own entry) | databases, anime, AcoustID | names to the video, aliases |
| `job_after_pick` (lookup after a new video) | same, via `run_check` | the video change is committed before it: OK |
| `job_fill_data` | `fetch_entry` before any write: OK; then `run_check` | names |
| `job_covers` (Automatic Cover, thumbnail) | image download | cover columns |
| `job_check_videos` | yt-dlp `read_video` | video state; on recovery, names |
| `job_find_uploads` | YouTube search | suggestions |
| `job_compare_uploads` | preview download | commits per upload: check |
| `job_download` / `download_track` | yt-dlp download | `set_video_state` on failure; check the success path |
| imports (`import_playlist`, `import_entry`) | playlist read, anime lookups in `detect` | new songs, aliases |
| `job_check_untracked` | playlist read, account check | per playlist |

## A guard so it stays fixed
A thread-local "this thread has an open write transaction" flag: set by the SQLAlchemy `after_flush` event, cleared
by `after_commit` / `after_rollback`. `metadata/http.py` (`get_json`, `get_bytes`, `download`, `acquire`) checks it.
- In tests: it raises. Every test that goes online through a monkeypatched provider then proves the rule.
- In the app: it logs a warning with the stack, once per place.
Every network call already goes through `http.py` (a hard rule), so this one check covers all of them.

## The UI part (independent, can come first)
While a job works on a song (`jobs.pending_for`), its cells, menus and buttons are drawn disabled, with "LibSync is
working on this song" on hover. The routes refuse like Undo does. The row already refreshes until the job is done.
This avoids wasted work (step 3 starting over), and it is clearer than an edit that silently starts the check over.
Edits of *other* songs need the write-step change above.

## Order of work
1. The guard in `http.py`, as a warning only, with a test helper that collects the warnings. Run the suite: the list
   of offenders is the to-do list (it should match the table above).
2. `Track.version` and the version check (StaleDataError handled as "changed").
3. `detect()` without writes (4.2); the import writes what it learned.
4. `run_check` / `check_track` in the three steps (with 4.1, the stages). Drop the save and restore.
5. Covers: fetch, then save.
6. The other jobs in the table, one by one.
7. The guard raises in tests.
8. Greying out the song at work (can be done any time).
9. Then Undo while a job works on *another* song is fine already; Undo on the song at work stays refused.

## Tests
- Two threads: a check whose provider blocks on an event, and an edit of another song. The edit returns at once.
- The same with an edit of the same song: the check starts over, and the edit stays.
- A provider that is down: nothing in the song changes, no History entry.
- The guard: a write, then an `http.get_json` in the same thread, raises in tests.
