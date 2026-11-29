# AGENTS.md

Local-first music library for YouTube-sourced music (anime/game OSTs, remixes). Local web UI, Windows.

## Stack
- Python 3.14, FastAPI + Jinja2 + HTMX (vendored in `static/`), no JS build
- SQLite via SQLModel; new model fields are auto-added as columns on startup (`db/session.py`)
- yt-dlp (import/download), ffmpeg (conversion), mutagen (tags), Pillow (covers), rapidfuzz
- Music databases: Deezer → iTunes → MusicBrainz, plus iTunes Japan for Japanese-script names (`metadata/musicdb.py`)
- Anime databases: AnimeThemes → Anime News Network encyclopedia (XML) → Jikan/MyAnimeList → AniList
  (`metadata/anime.py`). ANN is retried with AniList's official names when the spelling finds nothing.
- **Every online call goes through `metadata/http.py`** (`get_json`/`get_bytes`, or `http.acquire(provider)` before
  yt-dlp calls). Each provider has a `Limit` in `LIMITS` (min gap, per minute, per day; the published limit or a
  conservative one); calls are counted (data/api_usage.json, Settings page) and the daily budget is enforced
  (`LimitReached` → skip the provider). Never call a service directly, and add a `Limit` for any new provider.
  Retries on 429/503; a failing provider is skipped for 5 min. The User-Agent names the project repo, never the
  user's email.

## Run / test
```
.venv\Scripts\python -m music_organizer     # http://127.0.0.1:8765
.venv\Scripts\python -m pytest tests
```

## Core concepts
- **Track** = the song (stable). **Source** = an upload of it (can die). **AudioFile** = the file on disk (path relative to library root).
- Video metadata is snapshotted at import, so deleted videos don't lose the song.
- All metadata edits go through `services/edits.set_field`: manual edits are saved as a *guess* (✓, unlocked: a
  database match may correct it) or *locked* (🔒); automatic origins skip locked fields; every change is logged (undo).
- Each song is stored once. Playlists are published as `.m3u8` files and a `PLAYLISTS`/Grouping tag (`export/playlists.py`).
- Category source (`category_source`): detected | guess | playlist | manual. A playlist's default category is applied
  (as you type) only to songs whose category is a guess (`naming.apply_playlist_category`).
- File names/folders come from templates in config (`metadata/tagger.py`); `sync_track_file` renames + retags after changes.
- Long work runs in a single background worker (`services/jobs.py`); song jobs use `submit_tracks` + `track_scope`
  so rows show "Checking…" and refresh themselves until done.

## Naming rules
- **Match order** (`services/matching.check_track`): audio fingerprint (AcoustID, downloaded files only) → search with
  the song's names + alternative names → several readings of the YouTube title (free text) → hints from the video
  description ("Song:/Artist:"). Every stage needs title + artist + variant + length to agree; a fingerprint
  match whose variant disagrees becomes "Length?/doubt", never a silent match.
- **Guess vs lock**: unlocked fields are only search hints and are replaced by the database's names on a match
  (romaji kept over Japanese script); locked (🔒) fields are never changed automatically.
- **Trust**: a name is only trusted when a database agrees on title, artist, variant **and length**, or the user
  approves it (`user_approved`, "DB approved"). Pattern-parsed names are never trusted on their own. If the parsed
  name finds nothing, the original YouTube title is searched as free text; an entry counts only if its title AND an
  artist appear in the YouTube title and the length fits.
- **TV size is not a variant** (it's how the video was cut): it's stripped like noise, and the length check picks a
  database's "TV version" entry.
- **Variants** (nightcore, slowed, …) are part of a song's identity. Nightcore/slowed match the original entry only
  if the length ratio fits; remix/cover/live/extended need an entry of the same version.
- **Artists** are always a comma list `A, B, C` (`metadata/artists.py`): no feat./ft./featuring/starring/x/vs;
  featured artists in the title move to the artist list; a remix's remixer is added. `&` is not split (band names) —
  databases give exact separate names. Deezer lists only the main artist, so featured artists are kept on a match.
- **Romaji first**: anime names follow the `anime_name_language` setting (romaji default; english/native possible).
  On a database match, Japanese-script artist names are replaced by their known Latin alias.
- **Alternative names** (`Alias` table, `services/aliases.py`, Names page): artist / title / series spellings
  (romaji, English, Japanese, old names) → the library's canonical name. Learned from AniList/AnimeThemes/Jikan and
  confirmed matches; first canonical wins so manual choices stick. Used to canonicalize detected names and to search
  databases with other spellings.
- **Category**: strong signals (OP/ED markers, anime database hit, AniList for "X OST") win; otherwise the playlist's
  `default_category` replaces the guess.
- "Needs fixing" = video gone, no cover (unless the user chose none), or no database entry and not approved.

## Layout
`app.py` routes · `config.py` settings (`data/config.json`) · `importers/` · `sources/` (yt-dlp, download) ·
`metadata/` (title parser, artists, anime + music databases, tagger, covers) · `services/` (edits, library, naming,
matching, aliases, jobs) · `export/` · `templates/`

## Conventions
- User data lives in `data/` (git-ignored). Tests use a temp data dir and never hit the network
  (`anime_lookup=False`, `music_db_lookup=False`; providers are monkeypatched).
- Title parsing is rule-based (`metadata/title_parser.py`); add real-world titles as test cases in `tests/test_title_parser.py`.
- Never delete user files outside what the app created (m3u8 marker).
