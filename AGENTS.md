# AGENTS.md

Local-first music library for YouTube-sourced music (anime/game OSTs, remixes). Local web UI, Windows.

## Stack
- Python 3.14, FastAPI + Jinja2 + HTMX (vendored in `static/`), no JS build
- SQLite via SQLModel; new model fields are auto-added as columns on startup (`db/session.py`)
- yt-dlp (import/download), ffmpeg (conversion), mutagen (tags), Pillow (covers), rapidfuzz,
  pykakasi (Japanese readings, only to *compare* names across scripts: `metadata/romaji.py`)
- Music databases: Deezer → iTunes → MusicBrainz, plus iTunes Japan for Japanese-script names (`metadata/musicdb.py`); VocaDB for the
  producer of a song credited only to a voice synth (`metadata/vocadb.py`, `matching.voice_producers`)
- Anime databases: AnisongDB → AnimeThemes → Anime News Network encyclopedia (XML) → Jikan/MyAnimeList, plus
  AniList for official names and season numbers (`metadata/anime.py`; one season decision: `anime.season_from`;
  series alias groups carry the AniList id and the season of each name: `aliases.tie_series`). Every provider is retried with AniList's
  official names when the spelling finds nothing. AnisongDB is also searched by song title / artist
  (`find_song`): "which anime is this song from?" after a database check (`services/anime_info.py`).
- **Every online call goes through `metadata/http.py`** (`get_json`/`get_bytes`, or `http.acquire(provider)` before
  yt-dlp calls). Each provider has a `Limit` in `LIMITS` (min gap, per minute, per day; the published limit or a
  conservative one); calls are counted (`%LOCALAPPDATA%\LibSync\api_usage.json`, Services page) and the daily budget is enforced
  (`LimitReached` → skip the provider). Never call a service directly, and add a `Limit` for any new provider.
  Details: [docs/apis.md](docs/apis.md).
  Retries on 429/503; a failing provider is skipped for 5 min. The User-Agent names the project repo, never the
  user's email.

## Run / test
```
.venv\Scripts\python -m music_organizer     # http://127.0.0.1:8765 (pythonw: no console)
.venv\Scripts\python -m pytest tests
```
`python -m music_organizer` is the launcher (`launcher.py`; window and tray in `desktop.py`): it updates yt-dlp
once a day, starts the server (`server.py`) as a child process, shows the app in its own window (pywebview +
WebView2; `open_in = "tab"` or no WebView2: a browser tab) and starts the server again when it exits with
`EXIT_RESTART` (Restart button, top right). The tray icon shows only while there is no window. Pinning the window pins LibSync, not pythonw.exe (`desktop.set_relaunch`: `pythonw.exe "<repo>\LibSync.pyw"`, at most 255 characters). A second start brings the
first one's window back. Closing the window quits (during a job: finish in the background, or stop). Quit / Ctrl+C: `jobs.request_stop()`, then `server._finish()` (jobs stopped,
usage saved, WAL written back). Logs: `%LOCALAPPDATA%\LibSync\logs` (`logs.py`, `config.local_dir()`).
`setup.bat` (venv, packages, shortcuts) and `uninstall.bat` call `install.py` (shortcuts via WScript.Shell, listed
in `shortcuts.json`; uninstall removes them, the app id registry key and `config.local_dir()`, never the library).
Plan and what was built: [docs/plans/app-lifecycle.md](docs/plans/app-lifecycle.md).

## Core concepts
- **Track** = the song (stable). **Source** = an upload of it (can die). **AudioFile** = the file on disk (path relative to library root).
- Video metadata is snapshotted at import, so deleted videos don't lose the song.
- All metadata edits go through `services/edits.set_field`; every change is logged (undo). A field is automatic,
  a *hint* (💡 `hinted_fields`: searched with, a match may correct it and it stays a hint) or *locked* (🔒: never
  changed automatically). 🗑 (`naming.reset_field`) goes back to what an import of the video gives.
- Every database check starts from the video (`naming.start_from_video`): automatic fields are rebuilt, hints and
  locks stay; `log_net_changes` keeps one history entry per field. The Data state (`data_status`, judged by
  `matching.data_conflicts`) says whether the names fit the video. A doubt whose names fit the video is filled in
  as the best guess (`_apply_entry`, Data orange); "Use found DB Entry" re-runs the check with `accept=<db_id>`;
  "Mark wrong DB Entry" (`app.reject_entry`) rejects the entry and puts the names back to the video.
  "Remove DB Entry" does the same without the mark; "Add own DB Entry" (`musicdb.entry_from_link` /
  `fetch_entry`) judges one given entry with the same checks (`check_track(own=...)`).
- The **State** of a song has five parts (Video, Database, Data, Cover, File). Actions on one part change others:
  every action and its side effects are in [docs/song-states.md](docs/song-states.md). Button names live in
  `app.ACTIONS`: one name and one icon per action, everywhere (`L.<action>` renders both, `N.<action>` the name, `I.<action>` the icon alone). A search of one song is always `app.run_check`.
  Names and cover are either automatic or yours: "Fill in Data automatically" (`app.fill_data`) / "Automatic Cover"
  (`redetect_cover`) vs hints, locks and `matching.OWN_COVERS`. Nothing changes at app start or while a database
  is unreachable.
- Each song is stored once. Playlists are published as `.m3u` files (UTF-8, relative paths) and a `PLAYLISTS`/Grouping tag (`export/playlists.py`).
- Dead videos (`services/videos.py`): what YouTube's answers mean is decided in `sources/ytdlp.classify_error` /
  `read_video` only ("try again later" never marks a video dead); `Source.video_state` gone | blocked | members | age.
  A video gone before the import gets its details from the Wayback Machine (`metadata/archive.py`). *Find another
  Upload* compares the sound with the song's file (`fingerprint.similarity`); a replacement (`Source.replacement`)
  only gives the audio: the names come from the song's own video (`library.names_source`). Choosing an upload is
  `videos.use_upload` (History "video", Undo) + `app.refresh_after_pick` (as on import). One song: the upload
  window (`_picker.html`, `app.picker_*`), one upload at a time with a preview; the uploads the song already has come first (`videos.alternatives`), their sound is
  compared in the background (`app.job_compare_uploads`); "Show next" / "Previous upload" only look, "Find something else" on the last one marks those seen as wrong sources. Plan: [docs/plans/dead-videos.md](docs/plans/dead-videos.md).
- Untracked songs (`services/untracked.py`, Import page): what a check (at app start, when the Import page opens, "Check now") finds in the YouTube playlists and the
  library folder that no song has, and songs you took out of the playlist their video is in (`Untracked` rows); the database is right (a wrong link in a file is corrected).
  Files are imported by `importers/files.py`; a song without a video has its names in `Track.file_tags`.
  Rules: [docs/sync.md](docs/sync.md).
- The user's YouTube account (`sources/youtube_account.py`, optional, own Google app in Settings): `call()` is the
  only door to the YouTube Data API; the sign-in stays in `config.local_dir()`
  (what it reads, stores and changes is promised in `PRIVACY.md`: update it with any change). Only "Delete" on untracked videos
  (Import page, `untracked.delete_video`), "Replace song on Youtube" (`untracked.replace_on_youtube`) and adding / removing /
  deleting songs with YouTube chosen in the confirmation window (`app.change_playlist`, `app._delete` → `job_change_youtube`) change a playlist.
  What is only done locally shows in the song's Video: "Not in playlist" / "Still in playlist" (`untracked.mismatch`).
- Possible duplicates (`services/duplicates.py`): same sound (stored fingerprints), database entry or names; only a hint
  (tab "Duplicates?", song page), "Not a duplicate" is kept in `DuplicatePair`; "Merge into this song" is `duplicates.merge` (no Undo). Pass `duplicates.find(session)` to `track_view` in loops.
- YouTube cookies only where needed (`ytdlp.base_opts(cookies=True)`: 18+ videos, private playlists; yt-dlp gets a
  copy, `ytdlp.cookies_copy`: it rewrites the file it is given); signed in,
  yt-dlp needs Deno (`tools.deno_path`, downloaded like ffmpeg) and yt-dlp-ejs (`yt-dlp[default]`).
- Alternative names (`services/aliases.py`, Names page): a group = the names with one `canonical`; a name is in
  one group of its kind. Song titles belong to their song: kind `aliases.title_kind(track)` (`title:<id>`), never
  plain `"title"`; artists and series are shared. Learn names only through `aliases.add` / `aliases.join` (they keep one group per name, refuse
  multi-artist credits and respect what you took apart: `AliasPair`). `guess=True` for names the app concluded.
- The file remembers the song (`services/file_info.py`, the `LIBSYNC` tag): its uploads, where the sound came from, hints,
  locks, approvals, database entry. A new `Track` column you set or the app concludes belongs in `file_info.KEPT`.
- Category source (`category_source`): detected | guess | playlist | manual. A playlist's default category is applied
  (as you type) only to songs whose category is a guess (`naming.apply_playlist_category`).
- File names/folders come from templates in config (`metadata/tagger.py`); `sync_track_file` renames + retags after changes.
- Long work runs in a single background worker (`services/jobs.py`); song jobs use `submit_tracks` + `track_scope`
  so rows show "Checking…" and refresh themselves until done. A job can be stopped (✕ Stop, Quit): it stops at
  its next `ctx.progress()` or while waiting (`jobs.sleep`, used by `metadata/http.py`) by raising `JobCancelled`
  (a BaseException: `except Exception` doesn't catch it); the song it was on is not committed. So a job calls
  `ctx.progress()` at the start of each song, makes its online calls before it renames files, and commits per song.
- ffmpeg, fpcalc and Deno: the folder set in Settings (not Deno), else PATH, else the copy downloaded on request (Settings, ffmpeg
  banner) into `config.local_dir()\tools` (`services/tools.py`: GitHub release, SHA-256 checked; `ffmpeg_dir`,
  `fpcalc_path`). The launcher gives each server start the registry's current PATH (`launcher.server_env`), so
  a program installed while LibSync runs is found after ⏻ Restart.
- **Every program the app starts goes through `procs.py`** (`procs.run` / `procs.popen`: no console window flashes
  when LibSync runs without a console). Never call `subprocess` directly.

## Rules and API docs
The rules live in `docs/` (read them before changing any naming or matching code, and update them with it):
- [docs/naming-rules.md](docs/naming-rules.md): what title, artist, series, Info, category and variant should
  look like (romaji first, artist lists, clean series names, seasons in Info).
- [docs/matching-rules.md](docs/matching-rules.md): how a video is identified: trust, check order, length and
  variant rules, fingerprint choice, anime info, romaji sources.

- [docs/song-states.md](docs/song-states.md): the states of a song (Video, Database, Data, Cover, File), every
  action and what it changes implicitly. Update it with any change to an action.

- [docs/sync.md](docs/sync.md): files, library and YouTube playlists: what belongs together, what a check compares,
  how files are imported. Update it with any change to a check or an import.

- [docs/apis.md](docs/apis.md): every online service: what it is used for, its limits, what is sent. Update it
  with any change to `metadata/http.py` or a provider.

The rules describe what the code does. Diagnosed failures of check runs go in `docs/failures/` (one file per
run), not in the rules.

## Layout
`launcher.py` + `desktop.py` launcher (window, tray) · `install.py` shortcuts, uninstall · `server.py` web server · `procs.py` subprocesses · `logs.py` · `app.py` routes ·
`config.py` settings · `services/library_dir.py` (data move, backups, in-use marker, open/move library) · `importers/` · `sources/` (yt-dlp, download) ·
`metadata/` (title parser, artists, romaji, anime + music databases, tagger, covers) · `services/` (edits, library,
naming, matching, anime_info, aliases, jobs, search: the search boxes, which also find other spellings and typos) · `export/` · `templates/` · `docs/` (naming + matching rules)

## Conventions
- Data: the library's (database, covers, `settings.json`, `backups/`, `in-use.json`) in `<library>\.libsync`
  (`config.get_data_dir()`); this computer's (`settings.json` with `library_root` and the `config.COMPUTER_FIELDS`,
  usage, logs, staging, window size) in `%LOCALAPPDATA%\LibSync` (`config.local_dir()`). `load_config` /
  `save_config` merge and split the two `settings.json`. No library chosen yet (`config.is_set_up()`): every page
  leads to the welcome page and the database isn't opened. A folder without `.libsync\library.db` becomes a new library only after "Create a new, empty library?"
  (welcome page, Open another library). Syncthing's `library.sync-conflict-*.db` in `.libsync`: a banner on every
  page (`library_dir.db_conflicts`); "Use the other one" swaps at the next start (`finish_swap`), "Keep this one"
  moves it to `backups`. The repo's old `data/` is moved once at server start
  (`library_dir.migrate_legacy`, renamed to `data.moved`). A trial run on a database copy (`MUSIC_ORGANIZER_DATA`) keeps its computer
  settings in that folder's `local` (never the real library folder). Tests use a temp library and `LIBSYNC_LOCAL` and never hit the network
  (`anime_lookup=False`, `music_db_lookup=False`; providers are monkeypatched).
  The `env` fixture waits for the job worker (`jobs.wait_idle`) before it leaves a test's database: a job
  must never run in the next test.
- Title parsing is rule-based (`metadata/title_parser.py`); add real-world titles as test cases in `tests/test_title_parser.py`.
- Never delete user files outside what the app created (m3u marker, `playlists.M3U_MARKER`). The exception is "Delete" on
  an untracked file (`untracked.delete_file`): you ask for it, and it goes to the Recycle Bin (`recycle.py`).
- No emoji or symbol characters as icons in the UI: `icon('name')` (a Lucide icon from `static/icons.svg`, in the
  text colour). A new icon: add its Lucide SVG to the sprite as a `<symbol id="name">`.
- A link to another site gets `target="_blank"`: in the app window it then opens in your browser, not in the window.
- Deleting (songs, playlists, shortcuts, covers), taking songs out of a playlist and Reset Song ask in the app's own window, never the browser's `confirm()`:
  `{{ C.<key> }}` (texts in `app.CONFIRMS`) or `{{ confirm("Title?", "Text", "Note", "OK") }}` on the form, its button, a
  `type="button"` (htmx or onclick) or a tick box (asks when it is unticked). Tick boxes in that window: `confirm(..., options=[confirm_option(...)])`,
  for playlists `ask_playlist` / `ask_playlist_box`, for Delete Song `ask_delete_song`; a missing answer means: LibSync only, keep everything. Script and `<dialog>`: `templates/base.html`.
- A form that reloads the page keeps the scroll position (script in `templates/base.html`); redirect back to the
  page the form was on, with its query (`app._back_to_names`), never to a bare URL.
