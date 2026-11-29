# Music Organizer

A local-first music library for YouTube-sourced music (anime, game OSTs, remixes, unofficial uploads).
Each song is stored once, kept with consistent names and covers, and saved even when its YouTube video disappears.

## Run
Double-click `run.bat`, or:
```
.venv\Scripts\python -m music_organizer      # opens http://127.0.0.1:8765
```
Downloads need **ffmpeg**: `winget install Gyan.FFmpeg`, or set its folder in Settings.

## How it works
- **Track** = the song. **Source** = an upload of it (it can die and be replaced). **AudioFile** = the file on disk.
- Importing a playlist snapshots every video (title, channel, length, description, thumbnail), so a deleted video never loses the song.
- **Variants** (nightcore, slowed, sped up, remix…) are detected and kept separate. Replacements must match the variant.
- **Manual control:** click any cell to edit it. Edited fields are locked 🔒, so automation never overwrites them. Every change has history and undo.
- **Playlists without duplicates:** files live once in `Library/{category}/{series or artist}/`. Each playlist is published as
  1. an `.m3u8` file (relative paths) in the library,
  2. the `Grouping` / `PLAYLISTS` tag inside each file,
  3. optionally, hardlink folders for players that only understand folders (PC only).

Recommended players: **Musicolet** or **Poweramp** (Android), **MusicBee** or **foobar2000** (PC). Sync the library folder to your phone with **Syncthing**.

## Tests
```
.venv\Scripts\python -m pytest tests
```

## Roadmap
- Phase 2: import existing MP3 folders and merge duplicates, daily health check, scored replacement search, review queue.
- Phase 3: metadata lookups (MusicBrainz / VGMdb / AnimeThemes), better covers, more bulk tools.
