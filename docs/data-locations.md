# Where data lives

Code: `config.py`, `services/library_dir.py`, `server._prepare_library`, `db/session.py`.

| Place | `config.` | What |
|---|---|---|
| `<library>\.libsync` | `get_data_dir()` | `library.db`, `covers\`, library `settings.json` (formats, templates, categories, noise words, anime names, keys: AcoustID, Google client ID and secret), `backups\`, `in-use.json`. Hidden, with `.nomedia`. Goes wherever the library goes. |
| `%LOCALAPPDATA%\LibSync` | `local_dir()` | `settings.json` (`library_root` and `COMPUTER_FIELDS`: ffmpeg, fpcalc, cookies, "Open LibSync in", country, `deno_banner_closed`), `api_usage.json`, `logs\`, `cache\answers.sqlite` (the databases' answers, [apis.md](apis.md#kept-answers)), `cache\thumbnails\` (of found sources), `staging\`, `tools\`, `webview\`, `window.json`, `launcher.lock/json`, `shortcuts.json`, `youtube-account.json`, `videos-checked.txt`, `yt-dlp-updated.txt`, `yt-dlp-failed.json`, `cleaned-up.txt`, `clear-window-cache.txt`, `history\` (covers and files kept for Undo, 30 days: [history.md](history.md)). |

- `Config` is one object; `load_config` / `save_config` merge and split the two `settings.json`.
- Each has a spare copy (`settings.json.bak`, `config.write_settings`), read when the file is damaged. This computer's
  damaged without one: the welcome page asks for the library again.
- **Keys** (`config.KEY_FIELDS`) are in the library in plain text: every computer that opens it has them, whoever gets the folder too. The YouTube
  sign-in stays on this computer. *Create another library* can copy them (`start_library`).
- The Google client was this computer's until 2027-01: `config.move_keys` (server start, before the database is opened) puts it into the
  library, which keeps its own if it has one. It leaves this computer's file only once the library has it.
- New model fields are added as columns on startup (`db/session.py`). There are no data migrations: one library,
  changed in place when a change needs it. A removed field's column must be dropped too (a NOT NULL one makes
  every insert fail).
- **Overrides:** `LIBSYNC_LOCAL` (tests) replaces `local_dir()`; `MUSIC_ORGANIZER_DATA` (trial run on a database copy)
  replaces `get_data_dir()` and puts computer settings in its `local` folder, never the real library.

## Choosing a library
- Not set up (`config.is_set_up()`): every page leads to the welcome page; the database isn't opened.
- A folder without `.libsync\library.db` becomes a library only when you ask for one: "Create a new, empty library?" on the welcome page, **Create another
  library** in Settings (`/library/create`; *Open another library* leads there with the folder filled in). With music or a `.libsync` in it, it says first
  that the database may still be on its way (`sure`). On a new computer, wait until Syncthing has brought the database over.
- **Open another library** saves the pointer and restarts (the database is opened once per run). The folder picker is
  pywebview's dialog in the window; typed in a browser tab.
- **Move library here** (an empty folder): always copies, checks the database copy, switches, restarts; the restarted
  server deletes old files that have a same-size copy (others stay) and empty folders, Syncthing's `.stfolder` first (so
  Syncthing stops instead of syncing deletions). `desktop.ini` / `Thumbs.db` and the old folder stay. A stopped or
  failed copy removes what it copied.

## The daily clean-up
`services/cleanup.py`: a quiet job, once a day, 10 min after the app start at the earliest (`app.watch_cleanup`; `cleaned-up.txt`: the day of the last one).
One part that fails doesn't stop the others; the log says what was deleted.

| What | Deleted |
|---|---|
| Suggestions | after 7 days (`SUGGESTION_DAYS`), if the song's video works or it is local only. Not links you added, wrong sources, a song a job has |
| Previews | a day after they were needed last. Not those of suggestions, nor of a song that waits for another video (gone, 18+, none) |
| Thumbnails of sources no longer suggested | after a day |
| Covers and files kept for Undo | after 30 days ([history.md](history.md)) |
| `staging\`: downloads and imports LibSync didn't finish | after a day; picked files not while an import is queued or runs |
| `cache.db`, `cookies-in-use.txt` of older versions | after a day |

## Storage
Settings → App → Storage (`services/storage.py`, `_storage.html`, `GET /settings/storage` once the box is on the screen: the folder is read then, not on
every page). One line per part with its size, and the total of `local_dir()`. *Clear* asks first and says what it costs; a line has none left to clear: greyed out with the reason.

| Line | *Clear* deletes |
|---|---|
| Window's browser data | `Cache`, `Code Cache`, `GPUCache`, at the next start, before the window opens (`clear-window-cache.txt`, `storage.clear_window_cache` in the launcher). Never `Local Storage`: what the pages remember |
| Previews | all but those of a song a job has |
| Kept for Undo | automatic covers, which an Undo loads again ([history.md](history.md#kept-covers-and-files-this-computer)); the History rows from before 2027-01-01 get their address first. Not your own covers, audio files, covers of a song a job has or of another library |
| Kept answers | all ([apis.md](apis.md#kept-answers)) |
| Logs | older files; the ones in use are emptied |
| Programs, Everything else | no *Clear* |

No size limits: what is kept goes [on time](#the-daily-clean-up). On 2027-01-01 it was 359 MB in all (185 songs): browser data 196 (156 of it cache), programs 106, previews 25
(about 4 per video), Undo 19, kept answers 7, logs 5. What can grow: previews, and files kept for Undo (about 8 MB each; only those YouTube can't give back).

## Several computers
- **In use** (`in-use.json`: computer, pid, since, last_seen; heartbeat every 60 s, stale after 180 s): another computer
  with a fresh marker → a warning page, "Open it here anyway" takes it over. The database isn't touched until settled.
- **Sync conflicts:** a Syncthing `library.sync-conflict-*.db` in `.libsync` → a banner on every page with each song
  count (`library_dir.db_conflicts`). *Use the other one* swaps at the next start (`finish_swap`); *Keep this one* moves
  it to `backups`. Nothing deleted.
- **Backups:** daily `backups\library-YYYY-MM-DD.db` via the SQLite backup API, last 7 kept (`BACKUPS_KEPT`).
- Phone sync: exclude `.libsync` (players don't need it; `.nomedia` hides it from Android's media scan).

## Programs
ffmpeg (downloads), fpcalc (fingerprints) and Deno (recommended for every yt-dlp call, needed for signed-in ones): the folder set in Settings (not Deno), else
PATH, else a copy downloaded on request (Settings, Library page banner) into `local_dir()\tools\<program>`
(`services/tools.py`: GitHub release for this computer, SHA-256 required and checked, only the program files extracted,
an older copy replaced only once the new one starts). `tools.ffmpeg_dir`, `fpcalc_path`, `deno_path`.

**Newer versions** (`app.watch_updates`, `tools.look_for_updates`): once a week, 10 min after the app start at the earliest, GitHub is asked about the
downloaded copies; `tools\latest.json` keeps the answer, Settings → Setup says "Update available", so does a banner on the Library page. Nothing is downloaded by itself. ffmpeg's builds are
made daily: an update only once the copy is 90 days older. Programs on PATH or in your own folder aren't checked.

## Deleting user files
Never delete files LibSync didn't create (m3u: `playlists.M3U_MARKER`). Exceptions you ask for go to the Recycle Bin
(`recycle.py`): *Delete* on an untracked file, Delete Song without *Keep the file*, an overwritten or unused merged file.
