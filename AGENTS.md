# AGENTS.md

Local-first music library for YouTube-sourced music (anime/game OSTs, remixes). Local web UI, Windows.

## Stack
- Python 3.14, FastAPI + Jinja2 + HTMX (vendored in `static/`), no JS build
- SQLite via SQLModel; new model fields are auto-added as columns on startup (`db/session.py`)
- yt-dlp (import/download), ffmpeg (conversion), mutagen (tags), Pillow (covers), rapidfuzz
- Anime lookup: AnimeThemes → Jikan/MyAnimeList → AniList (`metadata/anime.py`)

## Run / test
```
.venv\Scripts\python -m music_organizer     # http://127.0.0.1:8765
.venv\Scripts\python -m pytest tests
```

## Core concepts
- **Track** = the song (stable). **Source** = an upload of it (can die). **AudioFile** = the file on disk (path relative to library root).
- Video metadata is snapshotted at import, so deleted videos don't lose the song.
- **Variant** (nightcore, slowed, …) is part of a song's identity; replacements must match it.
- A name is only trusted when a database (Deezer/MusicBrainz, `metadata/musicdb.py`) agrees on title, artist, variant
  **and length** (length ratio catches undetected nightcore/slowed), or when the user approves it. Matches bring the
  official cover. Name edits set `db_dirty` → "Recheck changed songs" (`services/matching.py`).
- All metadata edits go through `services/edits.set_field`: manual edits lock the field; automatic origins skip locked fields; every change is logged (undo).
- Each song is stored once. Playlists are published as `.m3u8`, a `PLAYLISTS`/Grouping tag, and optional hardlink folders (`export/playlists.py`).
- File names/folders come from templates in config (`metadata/tagger.py`); `sync_track_file` renames + retags after changes.
- Long work (import, download, re-detect, export) runs in a single background worker (`services/jobs.py`).

## Layout
`app.py` routes · `config.py` settings (`data/config.json`) · `importers/` · `sources/` (yt-dlp, download) · `metadata/` (title parser, anime lookup, tagger, covers) · `services/` (edits, library, naming, jobs) · `export/` · `templates/`

## Conventions
- User data lives in `data/` (git-ignored). Tests use a temp data dir and never hit the network (`anime_lookup=False`).
- Title parsing is rule-based (`metadata/title_parser.py`); add real-world titles as test cases in `tests/test_title_parser.py`.
- Never delete user files outside what the app created (m3u8 marker, folder-view marker).
