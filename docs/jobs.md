# Background jobs

`services/jobs.py`: three daemon worker threads (lanes), each with its own queue, progress stored in SQLite (`Job`).
Long work always runs here.
- **Long lane:** the jobs one after another, as they come.
- **Audio lane:** the same for the jobs that work on audio files (`AUDIO_KINDS`: `download`, `convert`, `normalize`, `sound`, `duplicates`). They don't wait for a
  search, and only one of them uses the processor at a time. Together with the long lane: the bulk lanes (`BULK`).
- **Quick lane:** a job of one song (`submit_tracks` with one id: a search, a download, a video check) and
  `QUICK_KINDS` (the playlist export, notices, the daily clean-up). They don't wait hours behind a bulk check.
- Two jobs never work on the same song at once: `track_scope` waits while another lane is on that song.
- `EXCLUSIVE` kinds (moving the library, renaming every file) start when the other lanes are idle; nothing starts
  beside them. While one waits, no other bulk job starts (or it might never be its turn); the quick lane goes on until the bulk lanes are idle.

## Writing a job
- `jobs.submit(kind, label, fn, *args, quiet=False)`; `quiet` = not in the jobs panel (checks LibSync starts itself).
- Song jobs: `jobs.submit_tracks` + `track_scope`, so rows show "Checking…" / "Working…" and refresh until done; songs not reached
  stop showing it when the job ends.
- Call `ctx.progress()` at the start of each song, make the online calls before renaming files, commit per song.
- A song job that goes online runs each song in a **replay unit** (`app.for_song`; a button: `app.song_change`):
  [replay.md](replay.md).
- A job that changes YouTube playlists waits in the [sign-in window](youtube-account.md#the-sign-in-window) when the sign-in has ended.
- A job of several songs that goes online loops with `outages.songs` ([outages.md](outages.md)).
- A job that runs a program per song (ffmpeg, fpcalc) does so [beside itself](#work-beside-the-job).
- `jobs.JobRefused(text)`: the job can't be done now and changed nothing; it ends as failed with that text.
- **Stopping:** `ctx.progress()`, `track_scope()` and waits (`jobs.sleep`, used by `metadata/http.py`; `check_stop`,
  also yt-dlp's progress hooks) raise `JobCancelled` when the job was cancelled or the app is closing. It is a
  `BaseException`: `except Exception` doesn't catch it. The song it was on is not committed.
- Tests: the `env` fixture waits for the workers (`jobs.wait_idle`) before leaving a test's database; a job must never
  run in the next test.

## Work beside the job
`services/beside.py`: while a program works on one song, the job goes on with the next one. Used by downloads (`app.job_download`), conversions (`app.job_convert`),
normalizing (`app.job_normalize`) and for the sound of files (`duplicates.check_sound`).

| Stage | Where | May |
|---|---|---|
| **prepare** | the job's thread | database, online calls; puts the input into `local_dir()\staging\<song id>` |
| **work** | a pool, `AT_ONCE` = 2, fingerprints and normalizing 4; never more than half the threads of the processor | `procs.run_stoppable` on files in staging (fpcalc reads the library's file, 0.15 s). No database, no online call, no library file, no `ctx` |
| **finish** | the job's thread | look at the song again, move the file, tags, History, commit |

- At most `AHEAD` = 3 songs (fingerprints and normalizing 8) are prepared and not finished. Progress and "Stopped after N of M" count finished songs.
- A song is the job's own (`track_scope`) from prepare to finish. Before the job waits for long, the open songs are finished (`jobs.will_wait`: outage
  window, hourly limit; `track_scope(before_wait=)`: a song another lane has, so two jobs never wait for each other).
- ✕ Stop ends the programs (`jobs.help_with`: `check_stop` works in the pool too); the open songs stay as they were, their staging is deleted.
- A song's failure is that song's: the others go on.
- **`beside.Ahead`:** only the work is done beside the job, for the next 3 files before the job gets to them, which then waits for the one it is at. For imports
  (`file_types.conversions`): a file has no song yet, and its import goes online itself.

### What gains from it
Per song, 32 threads, 187 files (downloads 2026-12-25, the rest 2027-01-01):

| | One at a time | Several at once |
|---|---|---|
| Conversion to mp3 | 2.7 s | 2: 1.6 s · 4: 0.64 s · 8: 0.43 s |
| Loudness | 0.88 s | 6: 0.18 s |
| Fingerprint (fpcalc) | 0.15 s | 4: 0.05 s · 8: 0.03 s |
| Video details + transfer | 1.7-2.3 s | nothing: YouTube's limit allows one call per 2.4 s |
| Rename + tags | 0.025 s | not worth it |
| Playlist export (all) | 0.2 s in total | not worth it |

So not threaded: several YouTube downloads, tags, renaming, database writes, the export. Searches: [plans/matching-rework.md](plans/matching-rework.md), section 7.

## Time left
In the panel, after the count: "about 14 min left"; a queued job: "takes about 15 min" (`services/time_left.py`).
- **At first** from the seconds per song of earlier jobs of the same function (`Job.task`, `Job.pace`; the slowest of the last
  3), else `DEFAULTS`, at the higher end: rather early than late. A new job function gets its line there (missing: `DEFAULT`).
- **Then** from its own speed (`RECENT`: its last 30 songs); after `OWN_SPEED` = 20 songs only from that.
- Waiting for a service, [YouTube's hourly limit](apis.md#youtubes-hourly-limit) or the sign-in (`time_left.paused`) doesn't count; meanwhile no time is shown.
- Not shown for a job that takes less than a minute (`WORTH_IT`). Rounded up: minutes, above 20 in steps of 5.
- Unknown to it: a service that will go down, a daily limit that runs out, another job using the same service.

## Behaviour
- The log: one line per song with its online calls per service (`app.for_song`, `http.counting`), one per job with
  totals and calls per song.
- ✕ Stop (`jobs.cancel`): the running job stops after the song it is on (that song stays as it was before; earlier
  songs keep their result) with "Stopped after N of M songs"; a queued job never starts. Quit and Restart stop it the
  same way (`jobs.request_stop`).
- A finished job leaves the panel after 2 min, a failed or stopped one after 10 (`SHOWN_AFTER_DONE` / `_PROBLEM`);
  Dismiss / *Clear finished jobs* remove them at once.
- Jobs interrupted by the last shutdown are marked failed at the next start and don't go on. Exception: renaming every
  file starts again (`app.rename_all`); not after ✕ Stop or *Stop it and quit*.
- Panel shown or hidden by the navbar button (remembered in `localStorage`, `html.jobs-off`; never chosen: hidden below
  1440 px); hidden, a red dot shows a running job.
