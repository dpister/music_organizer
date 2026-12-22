# Performance before the full library import: a plan (not built)

Written 2026-12-22, replacing the plan "Short write transactions" (`docs/plans/database-lock.md` in git history).
Open points it takes over: History review 2.7 (the database lock), code review 4.4 (`_localized_artists`) and 4.5
(`run_check`'s save and restore, `untracked_count()` on every page, the cost of `library_state`).

The whole library is going to be imported. Three things get worse with every song, and they come in this order:
1. **The database lock.** A song job holds SQLite's write lock while it waits for the network.
2. **The library page.** It builds every row of the library, and does it again every 3 s.
3. **API usage.** Many searches per song, one song at a time, iTunes at 20 calls a minute and 2000 a day.

The matching itself is not changed here. Reworking it (game music, `check_track` as stages) comes later, in its
own session: [matching-rework.md](matching-rework.md).

---

## Part 1: no write lock while online

### The problem
SQLite has one write lock for the whole database. A job takes it with its first write (an `UPDATE` sent by a flush)
and keeps it until `commit()`. A database check of one song (`app.run_check`) does this:
1. `start_from_video` puts the names back to the video. These are in-memory writes, flushed by the next query.
   `detect()` also writes alternative names (`aliases.add`, `aliases.tie_series`) and may ask the anime databases.
2. `check_track` asks Deezer, iTunes, MusicBrainz, AcoustID, the anime databases and VocaDB. Each call can take
   seconds. With rate limits and retries, a song can take a minute.
3. The cover may be downloaded (`apply_cover`).
4. `commit()` per song.

From step 1 to step 4 the lock is held. Meanwhile any write in the app waits: an edit, Undo, a playlist change, an
import, the jobs panel's progress. It fails after 30 s ("database is locked"). Today, Undo is refused while a job
works on the song. Edits are not refused; they just wait.

### The goal
- **Nothing holds the write lock while it waits for the network.** A write transaction lasts milliseconds.
- **An edit made while a song is checked is not lost.** The check takes it into account.
- The History stays one entry per action, and Undo works as now.
- The matching code (`check_track`, `detect()`, the rules in [matching.md](../matching.md)) does not change.

### Design: replay
Decided 2026-12-22, instead of splitting every job into read / online / write steps with a `Track.version` column.
That split needs `check_track` and `detect()` rewritten without writes. They will be reworked for game music anyway
([matching-rework.md](matching-rework.md)), so they are left as they are until then.

The work on one song runs as it does today, inside a *replay unit* (`jobs.replay(fn)`, name to be settled):
- A call to an online service while this thread has **no** write open is made as usual. Its answer (or its error) is
  kept for this song.
- A call while this thread **has** a write open stops the run: `NeedOnline` (a `BaseException`, like `JobCancelled`, so
  the `except Exception` around provider calls don't swallow it) is raised. The unit closes the session (rollback:
  the lock is released at once), makes the call with no transaction open, keeps its answer, and runs the song
  again from the start.
- A kept answer comes back at once. Each run gets further, until it finishes and commits. That last run is local
  work only.
- An edit you made meanwhile is read by the next run: it is part of the result, nothing is lost or skipped.
- The answers are kept per song and dropped after its commit.

```python
def replay(fn):              # fn(session) -> result; commits itself at the end
    for run in range(MAX_RUNS):
        try:
            with _session() as s:
                return fn(s)
        except NeedOnline as need:
            need.fetch()     # the session is closed: no transaction is open
    # still asking new questions (the song keeps changing): today's behaviour, with a warning in the log
    with http.online_while_writing(), _session() as s:
        return fn(s)
```

**Where the answers are kept.** At the top of `http.get_bytes` (so also `get_json`), keyed by URL, provider, method,
body and `Accept`. The provider pauses (`_down_until`) are checked after the kept answers, so a run sees the same
error the first one saw. yt-dlp calls don't go through `get_bytes`; their answers are kept by a small wrapper
(`http.remember(key, fn, *args)`) around each yt-dlp function a replay unit calls: `fetch_video_info`
(`matching._description`), `videos.read_video`, `fetch_playlist`. A slow local step is kept the same way: the audio
fingerprint (`fingerprint.fingerprint`, fpcalc, about 1 s).

**What a run must not do**, because a run can be thrown away:
- **Write files.** Covers are saved at commit (below). A file an action replaces still goes to `history.keep_file`,
  which only happens in the jobs that download (not replayed: see the table).
- **Count or collect in the job's own lists** (`counts`, `unread`, `problems`, `ImportReport`, `twins`...). The unit
  returns what the song gave; the job adds it up after the commit.
- **Commit halfway.** A job that commits in the middle of a song (`job_check_videos` before its `run_check`) becomes
  two units.
- **Call `ctx.progress()` with a write open.** It writes the Job row in another session of the same thread and would
  wait for its own lock. It stays at the start of each song, outside the unit.

**Offline.** When every database is unreachable, `run_check` says `unavailable`. Today it restores 12 fields by hand
(code review 4.5). Instead the unit rolls back and writes only `db_status = unavailable` and its note. A new `db_*`
field can no longer be forgotten there.

### Covers: saved at commit
`apply_cover` downloads and saves at once (`covers.save_cover` writes `covers/<id>.jpg`). Then:
- `apply_cover` keeps the new image in memory, per session (`covers.pending`), and sets `cover_path` as now.
- The History snapshot (`history._cover_file` and the hash in `snapshot`) reads the pending image when there is one.
- An `after_commit` hook writes it to disk; a rollback drops it.

### The guard: it stays fixed
A per-thread "this thread has an open write transaction" flag: set by SQLAlchemy's `after_flush` (and DML through
`do_orm_execute`), cleared by `after_transaction_end` of the outermost transaction. `metadata/http.py` checks it in
`get_bytes`, `download` and `acquire`, outside a replay unit:
- In the app: a warning in the log with the stack, once per place.
- In tests: it raises.

Every network call already goes through `http.py` (a hard rule), so this one check covers them all. Tests replace
the providers above `http.py`, so they don't reach the guard. The replay unit's own tests replace `http._fetch`
instead, and do.

### Which jobs go online while writing
| Job | Online part | What changes |
|---|---|---|
| `job_check_db` (Search Databases, Use found, Add own entry) | databases, anime, AcoustID, cover | replay unit per song |
| `job_after_pick` (lookup after a new video) | same, via `run_check` | replay unit (the video change is committed before) |
| `job_fill_data` | `fetch_entry`, then `run_check` | replay unit |
| `job_covers` (Automatic Cover, thumbnail) | image download | replay unit (covers saved at commit) |
| `job_check_videos` | yt-dlp `read_video`, Wayback Machine; on recovery `run_check` | two units: the video, then the names |
| `job_find_uploads` | YouTube search | search first, then write the suggestions |
| `job_compare_uploads` | preview download | already writes in short sessions: check only |
| `job_download` / `download_track` | yt-dlp download | download with no write open, then one short write |
| imports (`import_playlist`, `import_entry`) | playlist read, anime lookups in `detect` | read the playlist first; one unit per video |
| `job_check_untracked` | playlist read, account check | read first, then write per playlist |
| `job_change_youtube` (and the merge's YouTube box) | YouTube Data API | commit after each YouTube step; never replayed (a change is never sent twice) |

Step 1 below (the guard as a warning) checks this table against what really happens.

### The artist scans (code review 4.4)
A run does its local work again for every new call, so local work that grows with the library matters now:
- `matching.library_artist` reads the artist of every song, and then every artist alias. It runs once per artist
  per song, and `_localized_artists` calls it up to twice per name: quadratic over an import.
- `existing_spelling` (`ilike` over all songs) and `aliases.canonical` in `_localized_artists`' loop, the same.

Instead: an index of artist spellings by `core_tokens`, built once per job (or per replay unit) and updated when a
song's artist is written. `_localized_artists` gets the cleanup 4.4 describes: one pass, no `library_artist` twice.
The results must stay the same: the existing matching tests decide.

### Part 1 tests
- Two threads: a check whose provider (`http._fetch` replaced) blocks on an event, and an edit of another song. The
  edit returns at once.
- The same with an edit of the same song: the check runs again, and the edit stays (a locked field is kept).
- A provider that is down: nothing in the song changes but its Database state; no History entry for the names.
- A run that is thrown away writes no cover file; the committed one does, and its History entry has the old cover.
- The counts of a job are right when its songs ran several times.
- The guard: a write, then `http.get_json` in the same thread, raises in tests.
- Time: a song with 20 answers on a library of 5000 songs (generated) stays below a set limit per run.

---

## Part 2: the library page

### The problem
- `library_rows` builds a full row (`track_view`) for every song of the tab, up to 3000. Each row runs about six
  queries: file, playlists, uploads, YouTube playlist mismatches (`untracked.mismatch`), duplicates.
- The page asks `/library-state` every 3 s, and that builds every row again, only for the tab counts and the ids.
- Above 3000 songs, rows are cut off without a word.
- `untracked_count()` (the number at Import in the navigation bar) runs `untracked.listed()` on every page: all
  untracked rows, YouTube sources, files, playlists and members.
- These are reads: they don't block writes. But they take the CPU from the job thread (one Python thread runs at a
  time), and the page gets slower with every song.

### What changes
1. **Rows from a few queries.** Files, playlists, uploads, playlist members and duplicates for all songs of the page
   in one query each, then the rows from those (`track_views(session, tracks)`). `track_view` for one song uses the
   same code with one id.
2. **The tab counts without rows.** What a tab counts (`STATUS_TABS`) depends on a few columns and the file / video
   state. The counts come from one query over those, not from building every row.
3. **A light poll.** `/library-state` sends the counts, and only the songs changed since the last poll
   (`Track.updated_at`, plus the songs a job works on, `jobs.pending_for`). The page asks for those rows only.
   Nothing changed: an empty answer.
4. **No silent limit.** The rows come in pages of a few hundred, loaded while you scroll (HTMX `hx-trigger="revealed"`),
   sorted and filtered on the server as now. The search (`search.filter_tracks`) still runs over the whole library.
5. **`untracked_count()`** reads a number kept by the last check (`job_check_untracked`, an import, a delete), not the
   whole list.

### Part 2 tests
- The rows built in bulk are the same as `track_view` for each song (a library with files, playlists, duplicates,
  dead videos).
- The poll after one edit sends that song only.
- A library of 5000 generated songs: the page and the poll stay below a set time.
- The UI tests of the library page still pass ([ui.md](../ui.md)).

---

## Part 3: API usage

### The problem
- Every song searches Deezer, iTunes and MusicBrainz, and the Japanese stores for Japanese names. If nothing
  matches: the swapped search, the artist's recordings, several free-text searches, the description.
- iTunes allows one call per 3 s and 2000 a day: the real limit. A few thousand songs take days of budget.
- There is one job worker. Songs run one after another, and while a song waits for iTunes' gap nothing else
  happens. Every other job (a download, a video check) waits behind a bulk check.
- `http.acquire` waits for a provider's gap **while holding** `http._lock`: one provider's wait holds up every other
  provider's call too.

### What changes
1. **Measure first.** The calls per song and per provider for a sample of real songs (the Services page counts them
   per day; a log line per song with its calls). That decides which of the following pay off.
2. **`acquire` waits without the lock.** It reserves its slot under the lock and sleeps outside it. Needed before
   anything runs in parallel.
3. **A cache of answers that lasts.** The answers part 1 keeps per song are also saved
   (`local_dir()/cache/answers.sqlite`, its own file, not the library database), per provider with an age limit:
   searches 30 days, entries by id 90 days, never errors. A check again, or another song by the same artist, asks
   nothing. *Check now* on the Services page and a "search again" of one song ask afresh. The Services page shows
   the cache's size, with a button to empty it.
4. **Fewer searches per song.** Stop at the first provider whose match is sure, in the order of `musicdb.PROVIDERS`
   (Deezer first). iTunes only when Deezer isn't sure, or for the Japanese store. The free-text fallback with
   fewer readings on the slow providers. Each change is checked against `tests/test_matching.py` and a saved run of
   real songs (`docs/failures/`).
5. **Several songs at once.** A database check runs its songs in a few threads (3, say). Each thread works in its
   own replay unit, so no thread holds the lock while it waits (part 1). The per-provider limits stay global, so
   the providers are used fully instead of in turns. Progress still counts songs.
6. **Quick jobs don't wait behind a long check.** A second worker for short jobs (one download, one song's check,
   export), or the long checks yield between songs. To be decided when 5 is built.

### Part 3 tests
- The cache: a second check of the same song makes no call; an old answer is asked again; an error is never kept.
- `acquire`: two providers in two threads don't wait for each other.
- Parallel songs: three songs whose providers block, all three wait at once; the counts are right; stopping the job
  stops all three.

---

## Order of work
1. The guard in `http.py`, as a warning only, with a test helper that collects the warnings. Run the suite, and a
   real check of a few songs: the list of places is the to-do list (it should match the table).
2. The replay unit, the answers kept in `http.py`, `NeedOnline`. `run_check` and `job_check_db` first, with the
   part 1 tests.
3. Covers saved at commit.
4. Offline without the save and restore in `run_check`.
5. The artist index and `_localized_artists` (4.4). Measure a replayed song on a large generated library.
6. The other jobs of the table, one by one.
7. The guard raises in tests.
8. Greying out a song while a job works on it (independent, any time): its cells, menus and buttons are drawn
   disabled, "LibSync is working on this song" on hover, and the routes refuse like Undo does. Undo of the song at
   work stays refused; Undo of another song is fine once 2 is done.
9. Part 2: bulk rows, counts without rows, the light poll, pages while scrolling, `untracked_count`.
10. Part 3: measure, `acquire` without the lock, the cache of answers, fewer searches, several songs at once, the
    second worker.

Then the import of the whole library, and after it the matching rework ([matching-rework.md](matching-rework.md)).

## Docs to update with it
[jobs.md](../jobs.md) (replay units, several songs at once), [history.md](../history.md) (covers saved at commit),
[apis.md](../apis.md) (the cache, `acquire`), [ui.md](../ui.md) (the library page loading in pages, a song at work
greyed out), [states.md](../states.md) (offline), AGENTS.md (the replay rule for song jobs), and
[review/open-points.md](../review/open-points.md) when a part is done.
