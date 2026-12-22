# Performance before the full library import: a plan (part 1 built)

Written 2026-12-22, replacing the plan "Short write transactions" (`docs/plans/database-lock.md` in git history).
Open points it takes over: History review 2.7 (the database lock), code review 4.4 (`_localized_artists`) and 4.5
(`run_check`'s save and restore, `untracked_count()` on every page, the cost of `library_state`).

The whole library is going to be imported. Three things get worse with every song, and they come in this order:
1. **The database lock.** A song job holds SQLite's write lock while it waits for the network.
2. **The library page.** It builds every row of the library, and does it again every 3 s.
3. **API usage.** Many searches per song, one song at a time, iTunes at 20 calls a minute and 2000 a day.

**State (2026-12-22):** parts 1 and 2 are built (part 2 without the Names items, see there). Greying out a song at
work (step 8) is dropped (decided 2026-12-22). How it works now: [jobs.md](../jobs.md#replay-units-no-write-lock-while-online),
[ui.md](../ui.md#the-library-pages-rows). Part 3: 1, 2, 3 and 6 built; 4 and 5 moved to the matching rework
([matching-rework.md](matching-rework.md), sections 6 and 7).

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

**Offline.** When every database is unreachable, `run_check` says `unavailable`. It restored 12 fields by hand
(code review 4.5). Built: it puts back *every* Track column as it was before the check, and a song without an entry
keeps only `OFFLINE_COLUMNS` (its Database state says the check couldn't be done). A new column can't be forgotten.
(Rolling the session back instead would also undo what the caller did before `run_check`.)

### Covers: put back when a run is thrown away
Built differently from the first idea (keep the new image in memory until commit): `covers.save_cover` notes the
file it is about to write (`replay.keep_for_run`), and a run that is thrown away puts the file back as it was. Every
reader (the History snapshot and its hash, the tags written into the song's file) keeps reading the file on disk.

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
| Job | Online part | Built |
|---|---|---|
| `job_check_db` (Search Databases, Use found, Add own entry) | databases, anime, AcoustID, cover | replay unit per song |
| `job_after_pick` (lookup after a new video) | same, via `run_check` | replay unit for the lookup; the file after it, same History entry |
| `job_fill_data` | `fetch_entry`, then `run_check` | replay unit |
| `job_covers` (Automatic Cover, thumbnail) | image download | replay unit |
| `job_check_videos` | yt-dlp `read_video`, Wayback Machine; on recovery `run_check` | two units: the videos, then the names |
| `job_find_uploads` | YouTube search | replay unit (the search answers kept) |
| `job_bulk_entries`, `job_reset`, `job_reset_fields` | anime databases (names back to the video), cover | replay unit |
| Row and song page buttons (`row_action`, `detail_action`) | cover, anime databases, YouTube, a video's details | replay unit (`app.song_change`) |
| `job_compare_uploads` | preview download | unchanged: already writes in short sessions |
| `job_download` / `download_track` | yt-dlp download, thumbnail | unchanged order: both online before the first write (thumbnail moved up) |
| imports (`import_playlist`, `import_entry`) | playlist read, anime lookups in `detect`, thumbnail | thumbnail fetched before the writes; each video committed |
| `job_check_untracked` | playlist read, account check | unchanged: it commits before each read |
| `job_change_youtube` (and the merge's YouTube box) | YouTube Data API | unchanged: commits after each YouTube step |

The guard raises in tests, and logs in the app (`%LOCALAPPDATA%\LibSync\logs`): a warning "Online (…) while holding
the database write lock" names a place this table missed.

### The artist scans (code review 4.4)
A run does its local work again for every new call, so local work that grows with the library matters now:
- `matching.library_artist` reads the artist of every song, and then every artist alias. It runs once per artist
  per song, and `_localized_artists` calls it up to twice per name: quadratic over an import.
- `existing_spelling` (`ilike` over all songs) and `aliases.canonical` in `_localized_artists`' loop, the same.

Built: an index of artist spellings by `core_tokens`, once per session (`matching._artist_index`), built again
when another song's artist changes in the session. With 5000 songs, `library_artist` took 100 ms a call; now under
10 ms, and a whole replayed check runs in about 7 ms a run. The results are the same (same songs, same order).
Not done: 4.4's cleanup of `_localized_artists` itself (five exits, three passes): no longer needed for speed, left
for the matching rework ([matching-rework.md](matching-rework.md)).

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

## Part 2: the library page (and the other big pages)

### The problem
- `library_rows` builds a full row (`track_view`) for every song of the tab, up to 3000. Each row runs about six
  queries: file, playlists, uploads, YouTube playlist mismatches (`untracked.mismatch`), duplicates.
- The page asks `/library-state` every 3 s, and that builds every row again, only for the tab counts and the ids.
- Above 3000 songs, rows are cut off without a word.
- `untracked_count()` (the number at Import in the navigation bar) runs `untracked.listed()` on every page: all
  untracked rows, YouTube sources, files, playlists and members.
- These are reads: they don't block writes. But they take the CPU from the job thread (one Python thread runs at a
  time), and the page gets slower with every song.
- Every button of the Actions box (Search Databases, Download, covers...) posts a form and loads the whole page
  again. While the next page comes, the page is dimmed and can't be used (`body.page-busy`, base.html: the window has
  no loading bar of its own). Seen 2026-12-22: at the start of a bulk Search Databases the screen stays dimmed for
  a long time, because the page is built again while the new job starts and takes the CPU too.
- Three other pages build everything on every load. They don't poll, but every button on them loads the page again:
  - **One playlist** (`/playlists/{id}`): a full `track_view` per song plus `duplicates.find`, the library page's
    problem for a big playlist.
  - **The playlists overview** (`/playlists`): every playlist's songs read twice (count, missing files), then a query
    per song for its file and a check on disk; a song in five playlists is checked five times.
  - **Names** (`/names`): every song read on every tab (only the Song titles tab and the search need them); every
    alias read for the "My corrections" count (`aliases.corrections`); the hints (`aliases.hints`) computed over all
    names of the tab on each load; up to 5000 groups shown at once; every button and every search builds the whole
    page again.

### Measured (5000 generated songs, each in two playlists, half with a file)
| | Before | After |
|---|---|---|
| Library page | 19 s (3000 rows, 42 MB of HTML) | 0.6 s (150 rows, 2.3 MB; the next 150: 0.7 s) |
| `/library-state` (every 3 s) | 17 s | 0.4 s after a change, 3 ms without |
| A playlist of all 5000 songs | 30 s | 1.4 s (7 MB of HTML) |
| A playlist of 500 songs | 3 s | 0.15 s |
| Playlists overview | 2.8 s | 0.1 s |
| Number at Import (every page, jobs panel every 2 s), 5300 YouTube playlist videos | 1.1 s | once after a write |
| Names | 0.2–0.5 s | unchanged |

Most of the 17 s was `tools.deno_path()`: a search of PATH (5 ms), done twice per row. Now once per page.

### What changes
Built 2026-12-22: 1–8 (3 and 4 differently, see below); 9 left (Names is fast enough: 0.4 s at 5000 songs and
3000 artist names, half of it drawing the page).
1. **Rows from a few queries.** Files, playlists, uploads, playlist members and duplicates for all songs of the page
   in one query each, then the rows from those (`track_views(session, tracks)`). `track_view` for one song uses the
   same code with one id.
2. **The tab counts without rows.** What a tab counts (`STATUS_TABS`) depends on a few columns and the file / video
   state. The counts come from one query over those, not from building every row.
3. **A light poll.** `/library-state` sends the counts, and only the songs changed since the last poll
   (`Track.updated_at`, plus the songs a job works on, `jobs.pending_for`). The page asks for those rows only.
   Nothing changed: an empty answer.
   Built with `rows.changes` instead of `Track.updated_at` (most changes don't set it: downloads, the Database
   state, uploads): every commit counts the songs its writes touched (Track, Source, AudioFile, PlaylistEntry,
   DuplicatePair; a playlist or an UPDATE statement: all), and the jobs count a song queued or done. Counted after
   the commit, so a page reading in between never misses it. Nothing changed: the last answer (worked out again
   after 30 s at the latest, for a file deleted outside the app).
4. **No silent limit.** The rows come in pages of a few hundred, loaded while you scroll (HTMX `hx-trigger="revealed"`),
   sorted and filtered on the server as now. The search (`search.filter_tracks`) still runs over the whole library.
   Built: 150 rows a time (`intersect once`: works in a scrolling box too); "Select all" loads the rest first.
5. **`untracked_count()`** reads a number kept by the last check (`job_check_untracked`, an import, a delete), not the
   whole list. Built: worked out again only after a write to a table it reads (`rows.changes.writes`).
6. **Buttons that only start a job don't load the page again.** Search Databases, Use found DB Entry, Download,
   Check Video, Find another Upload, the covers, Recheck changed songs: the Actions box posts them with HTMX; the
   answer is the jobs panel (the job is there at once) and the rows of the chosen songs ("Checking…", queued). No
   dimming, the selection and the scroll position stay. Buttons that change what the page shows (edits of the
   selected songs, playlists, delete) still load it again, short after 1–3. The dimming stays for those, as the
   sign that the next page is coming.
7. **One playlist** uses the bulk rows of 1 (`track_views`). Pages while scrolling only if playlists get that long.
8. **The playlists overview:** one query for every playlist's count, one for the files of all members; each file is
   checked on disk once.
9. **Names:** the songs only where they are needed (Song titles tab, search); the corrections count from a cheap
   query, the full lists only on their tab; the hints kept until a name or a pair changes (like `duplicates.find`);
   the groups in pages while scrolling; the buttons answer with the changed group instead of the whole page where
   that is simple.

### Part 2 tests
- The rows built in bulk are the same as `track_view` for each song (a library with files, playlists, duplicates,
  dead videos).
- The poll after one edit sends that song only.
- A library of 5000 generated songs: the page and the poll stay below a set time; so do a playlist of all of them,
  the playlists overview and the Names page.
- The playlists overview shows the same counts and missing files as before; Names shows the same groups, hints and
  corrections count as before.
- The UI tests of the library page still pass ([ui.md](../ui.md)).
- A button that starts a job answers with the jobs panel and the rows, not a redirect; the job is queued once.
- Built: tests/test_rows.py (the Names items are not built: its tests stay to do).

---

## Part 3: API usage

### The problem
- Every song searches Deezer, iTunes and MusicBrainz, and the Japanese stores for Japanese names. If nothing
  matches: the swapped search, the artist's recordings, several free-text searches, the description.
- iTunes allows one call per 3 s and 2000 a day: the real limit. A few thousand songs take days of budget.
- There is one job worker. Songs run one after another, and while a song waits for iTunes' gap nothing else
  happens: the other services, each with a limit of its own, are idle. Every other job (a download, a video check) waits behind a bulk check.
- `http.acquire` waits for a provider's gap **while holding** `http._lock`: one provider's wait holds up every other
  provider's call too.

### What changes
Built 2026-12-22: 1, 2, 3, 6. 4 and 5 moved to [matching-rework.md](matching-rework.md) (sections 6 and 7): they
change or may change which entries are found, and are decided with the numbers of a real run (the log lines of 1):
- **4 (fewer searches)** changes which entries are found. It needs a run of real songs before and after
  (`docs/failures/`), which takes the network; and it overlaps with the matching rework.
- **5 (several songs at once)** pays off only where the calls spread over several services. If iTunes dominates the
  per-song counts it gains little; the kept answers (3) already take the repeated calls away. Its risk: module-level
  state in the matching code used from several threads at once.

1. **Measure first.** The calls per song and per provider for a sample of real songs (the Services page counts them
   per day; a log line per song with its calls). That decides which of the following pay off.
   Built: `http.counting()` per thread; `app.for_song` logs "Calls for song N “title”: itunes 4, deezer 3 ...
   (answered from the cache: 5)", and each job a line with its totals and the calls per song.
2. **`acquire` waits without the lock.** It reserves its slot under the lock and sleeps outside it. Needed before
   anything runs in parallel.
3. **A cache of answers that lasts.** The answers part 1 keeps per song are also saved
   (`local_dir()/cache/answers.sqlite`, its own file, not the library database), per provider with an age limit:
   searches 30 days, entries by id 90 days, never errors. A check again, or another song by the same artist, asks
   nothing. *Check now* on the Services page and a "search again" of one song ask afresh. The Services page shows
   the cache's size, with a button to empty it.
   Built: `metadata/answers.py`, in `get_bytes` (below the answers part 1 keeps per song); [apis.md](../apis.md#kept-answers).
4. **Fewer searches per song.** Stop at the first provider whose match is sure, in the order of `musicdb.PROVIDERS`
   (Deezer first). iTunes only when Deezer isn't sure, or for the Japanese store. The free-text fallback with
   fewer readings on the slow providers. Each change is checked against `tests/test_matching.py` and a saved run of
   real songs (`docs/failures/`).
5. **Several songs at once: different services at the same time, never more calls to one.** This does *not* get
   around a limit: a service counts the calls from this computer (its IP address, or the key), not per connection.
   Three threads asking iTunes would only reach iTunes' 20 calls a minute sooner and get blocked. The limits in
   `http.LIMITS` therefore stay global: all threads share each service's budget and gaps.
   What it gains is the waiting time. Today a song asks Deezer, then iTunes, then waits 3 s for iTunes' next slot,
   then MusicBrainz...; meanwhile every other service is idle, although each has a limit of its own. With a few
   songs at once (3, say), song A waits for iTunes while song B asks Deezer and song C MusicBrainz. Each thread works
   in its own replay unit, so none holds the lock while it waits (part 1). Progress still counts songs.
   It doesn't help where one service is the bottleneck: if nearly every song needs iTunes, the songs still go at
   iTunes' pace (one call per 3 s). That is why 3 and 4 (ask less) come first, and 2 (`acquire` without the lock) is
   needed before it.
6. **Quick jobs don't wait behind a long check.** A second worker for short jobs (one download, one song's check,
   export), or the long checks yield between songs. To be decided when 5 is built.
   Built: a quick lane (jobs of one song, the export, notices) beside the long one; two jobs never on one song at
   once; moving the library and renaming every file run alone ([jobs.md](../jobs.md)).

### Part 3 tests
- The cache: a second check of the same song makes no call; an old answer is asked again; an error is never kept.
- `acquire`: two providers in two threads don't wait for each other.
- Parallel songs: three songs whose providers block, all three wait at once; the counts are right; stopping the job
  stops all three.
- Built: tests/test_answers.py (the cache, the counts, `acquire`), tests/test_jobs.py (the lanes).

---

## Order of work
Done 2026-12-22: 1–7. Step 8 is dropped (decided 2026-12-22): an edit made while a job works on the song goes through
and is taken into the job's last run, so there is nothing to protect. Greying out would also block songs a *queued*
job will only reach later (`jobs.pending_for` marks them too). Only Undo / redo of a song at work stay refused, and
they already are: the button is greyed out with the reason, and the route refuses (`history.undo_problem`).

Known and accepted (decided 2026-12-22): an edit saved in the very milliseconds of a job's last run of that song can
lose its value to the job's (last write wins, per field). The lock or hint stays, the song stays consistent, the cell
shows the other value, and typing it again fixes it. A version column would close this window; not worth it.

1. The guard in `http.py`, as a warning only, with a test helper that collects the warnings. Run the suite, and a
   real check of a few songs: the list of places is the to-do list (it should match the table).
2. The replay unit, the answers kept in `http.py`, `NeedOnline`. `run_check` and `job_check_db` first, with the
   part 1 tests.
3. Covers saved at commit.
4. Offline without the save and restore in `run_check`.
5. The artist index and `_localized_artists` (4.4). Measure a replayed song on a large generated library.
6. The other jobs of the table, one by one.
7. The guard raises in tests.
8. ~~Greying out a song while a job works on it~~: dropped, see above. Undo of the song at work stays refused (built
   before); Undo of another song works while a job runs.
9. Part 2: bulk rows, counts without rows, the light poll, pages while scrolling, `untracked_count`, the Actions
   box without page loads; then one playlist, the playlists overview, Names. Done 2026-12-22 except Names (not
   needed for now: measured).
10. Part 3: measure, `acquire` without the lock, the cache of answers, fewer searches, several songs at once, the
    second worker. Done 2026-12-22: measuring, `acquire`, the cache, the second worker. Fewer searches and several
    songs at once: moved to [matching-rework.md](matching-rework.md).

Then the import of the whole library, and after it the matching rework ([matching-rework.md](matching-rework.md)).

## Docs to update with it
[jobs.md](../jobs.md) (replay units, several songs at once), [history.md](../history.md) (covers saved at commit),
[apis.md](../apis.md) (the cache, `acquire`), [ui.md](../ui.md) (the library page loading in pages, a song at work
greyed out), [states.md](../states.md) (offline), AGENTS.md (the replay rule for song jobs), and
[review/open-points.md](../review/open-points.md) when a part is done.
