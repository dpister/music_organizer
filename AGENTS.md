# AGENTS.md

Local-first music library for YouTube-sourced music (anime/game OSTs, remixes). Local web UI in its own window, Windows.
**Docs index: [docs/README.md](docs/README.md).** The docs describe what the code does: read the relevant one before
changing naming, matching, an action, a search or an import, and update it in the same change.

## Documentation
- Information dense, not verbose: facts and code names, no narration.
- More, smaller files: split a topic out when it stands on its own; add it to [docs/README.md](docs/README.md).
- No duplicate information: state a fact once and link to it.

## Stack
Python 3.14, FastAPI + Jinja2 + HTMX (vendored in `static/`, no JS build), SQLite via SQLModel, yt-dlp, ffmpeg,
mutagen, Pillow, rapidfuzz, pykakasi (readings only to *compare* names: `metadata/romaji.py`), pywebview + pystray.
Music databases Deezer → iTunes → MusicBrainz (+ iTunes Japan), AcoustID, VocaDB; anime databases AnisongDB →
AnimeThemes → ANN → Jikan, plus AniList ([docs/apis.md](docs/apis.md)).

## Run / test
```
.venv\Scripts\python -m music_organizer     # launcher: window + server on http://127.0.0.1:8765 (pythonw: no console)
.venv\Scripts\python -m pytest tests
```
Launcher, server, window, setup: [docs/app-lifecycle.md](docs/app-lifecycle.md). Logs: `%LOCALAPPDATA%\LibSync\logs`.

## Hard rules
- **Vocabulary** ([docs/vocabulary.md](docs/vocabulary.md)): one word per thing. UI text and docs use its UI word,
  code its code name, never one of its *not* words; action names and state labels capitalize the part words. A new
  thing gets its row there first.
- **Online calls only through `metadata/http.py`** (`get_json` / `get_bytes` / `download`, `http.acquire(provider)`
  before yt-dlp). Every provider has a `Limit` in `LIMITS` and a `SERVICES` entry. The User-Agent names the repo,
  never the user's email.
- **Subprocesses only through `procs.py`** (`procs.run` / `procs.popen`): no console window flashes. Never `subprocess`.
  A song's program in a job: `procs.run_stoppable` in the pool of `services/beside.py`; that code touches neither the database nor the network
  ([docs/jobs.md](docs/jobs.md#work-beside-the-job)).
- **YouTube Data API only through `sources/youtube_account.call()`**; update `PRIVACY.md` with any change to what it
  reads, stores or changes.
- **Metadata edits only through `services/edits.set_field`**. Fields are automatic, hint or locked:
  [docs/fields.md](docs/fields.md). A search of one song is always `app.run_check`, and
  only a search looks names up: putting them back (reset, remove, *Automatic Data*) asks nothing online.
- **Every action on a song runs inside `history.action(session, track, key)`** (one History entry, Undo / redo of the
  whole action; nothing changed: no entry). A file an action replaces goes to `history.keep_file`, not the Recycle Bin.
  YouTube steps: `history.youtube_step` ([docs/history.md](docs/history.md)).
- **An action that changes YouTube too changes YouTube first**, LibSync only when that is done: `services/youtube_first.py`
  ([docs/youtube-account.md](docs/youtube-account.md#order-youtube-first-then-libsync)).
- **Alternative names only through `aliases.add` / `aliases.join`**; song titles use kind `aliases.title_kind(track)`,
  never `"title"`; `guess=True` for concluded names ([docs/aliases.md](docs/aliases.md)).
- **What YouTube's errors mean** is decided only in `sources/ytdlp.classify_error` / `read_video`; "try again later"
  never marks a video dead. yt-dlp only through `ytdlp.youtube_dl`; `cookies=True` only where needed.
- **A new `Track` column** you set or the app concludes belongs in `services/file_info.KEPT` (the `LIBSYNC` tag).
- **Jobs:** long work runs in `services/jobs.py`; song jobs use `submit_tracks` + `track_scope` (three lanes run at once: it keeps two jobs off one song), call `ctx.progress()`
  at the start of each song, go online before renaming files, commit per song. `JobCancelled` is a `BaseException`
  ([docs/jobs.md](docs/jobs.md)). Several songs online: loop with `outages.songs` ([docs/outages.md](docs/outages.md));
  searches with `collect=True`: what a database doesn't answer is asked again in the background ([docs/collector.md](docs/collector.md)).
- **Never online while holding the database write lock:** a song job that goes online runs each song in a replay unit
  (`app.for_song` / `app.song_change`, `services/replay.py`); it returns its result instead of collecting it, and
  doesn't commit before its last online call. Tests raise `OnlineWhileWriting` otherwise
  ([docs/replay.md](docs/replay.md)).
- **Nothing changes at app start** or while a database is unreachable ([docs/states.md](docs/states.md#app-start)).
- **Songs, covers and settings are written only through `safe_files.py`** (copy, fsync, swap:
  [docs/files.md](docs/files.md#power-cuts)); never into the file itself.
- **Never delete user files** LibSync didn't create (m3u: `playlists.M3U_MARKER`); files the user asks to delete go
  to the Recycle Bin (`recycle.py`).
- **UI** ([docs/ui.md](docs/ui.md)): action names and icons only from `app.ACTIONS` (`L.` / `N.` / `I.`); icons only
  `icon('name')` (Lucide sprite `static/icons.svg`), never emoji; destructive actions confirm in the app's own window
  (`{{ C.<key> }}` / `{{ confirm(...) }}`), never `confirm()`; options that act on YouTube are always shown,
  greyed out with `yt.why` / `yt.for_playlist(pl)` without a working sign-in; external links `target="_blank"`; forms redirect back
  with their query (`app._back_to_names`).
- **Tests** use a temp library and `LIBSYNC_LOCAL`, never the network (`anime_lookup=False`, `music_db_lookup=False`,
  providers monkeypatched). The `env` fixture waits for `jobs.wait_idle`. Title parsing is rule-based: add real titles
  to `tests/test_title_parser.py`. Pages are tested by the app's names (`conftest.has_action` / `action_at` / `step` /
  `has_mark`), never by markup.

## Core concepts
- **Track** = the song. **Source** = one upload or link of it (YouTube, SoundCloud, …; snapshotted at import; can die); the one in use is its **Video**. **AudioFile** = the file
  (path relative to the library root). Each song is stored once; playlists are `.m3u` files + a tag ([docs/files.md](docs/files.md)).
- A song's State has five parts (Video, Database, Data, Cover, Audio File): [docs/states.md](docs/states.md); every action and
  its side effects: [docs/actions.md](docs/actions.md).
- Every check starts from the song's own video (`naming.start_from_video`, `library.names_source`); hints and locks
  stay. Matching rules: [docs/matching.md](docs/matching.md); anime: [docs/anime.md](docs/anime.md); output format:
  [docs/naming.md](docs/naming.md).
- Dead videos, replacements and the source window: [docs/sources.md](docs/sources.md). Untracked songs and imports:
  [docs/sync.md](docs/sync.md). Duplicates: [docs/duplicates.md](docs/duplicates.md).
- Data: the library's in `<library>\.libsync` (`config.get_data_dir()`), this computer's in `%LOCALAPPDATA%\LibSync`
  (`config.local_dir()`): [docs/data-locations.md](docs/data-locations.md). New model fields become columns on startup
  (`db/session.py`).
- Diagnosed failures of search runs go in `docs/failures/` (one file per run), not in the rules.

## Layout
`music_organizer/`: `launcher.py` + `desktop.py` (window, tray) · `server.py` · `install.py` (shortcuts, uninstall) ·
`procs.py` · `protect.py` (Windows encryption) · `ytdlp_update.py` · `logs.py` · `recycle.py` · `safe_files.py` · `config.py` · `countries.py` (ISO 3166 names) · `app.py` (routes, `ACTIONS`, `CONFIRMS`, jobs) · `db/` (models,
session) · `importers/` (playlists, files) · `sources/` (yt-dlp, download, YouTube account) · `metadata/` (title
parser, artists, voices, romaji, anime + music databases, VocaDB, archive, fingerprint, tagger, mp3_gain, opus_gain, covers, http) ·
`services/` (edits, automatic, verified, history, library, library_dir, rows, naming, matching, anime_info, aliases, videos, untracked, duplicates,
file_info, file_types, normalize, youtube_first, youtube_units, sign_in, setup, search, search_log, outages, collector, follow_up, connection, tools, jobs, beside, cleanup, storage, time_left) · `export/` (playlists) · `templates/` · `static/`.
