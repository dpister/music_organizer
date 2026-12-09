# LibSync

A local-first music library for YouTube-sourced music including special handling for music that is difficult to tag, like anime songs, game OSTs, remixes and unofficial uploads.
Each song is stored once, kept with consistent names and covers, and saved even when its YouTube video disappears.

## Run
Double-click `run.bat`, or:
```
.venv\Scripts\python -m music_organizer      # LibSync in its own window (the console shows the log)
.venv\Scripts\pythonw -m music_organizer     # the same without a console window
```
- LibSync opens in **its own window** (Microsoft WebView2, part of Windows; Settings → App → "Open LibSync in" can
  make it a browser tab). Links to other sites open in your browser.
- **Closing the window quits LibSync.** While a job runs it asks: finish in the background (the window goes away,
  an icon by the clock shows LibSync is still working, and it quits when the job is done) or stop the job and quit.
  The icon by the clock appears only while LibSync runs without a window.
- **Quit / Restart:** the ⏻ menu at the top right. Ctrl+C in the console also quits (once is enough). A running
  job stops after the song it is on; that song stays as it was.
- Starting it again while it runs brings its window back.
- yt-dlp is updated once a day when LibSync starts (YouTube changes often).
- Logs: `%LOCALAPPDATA%\LibSync\logs` (`libsync.log` = the server, `launcher.log`).

## Setup (Windows)

### ffmpeg (needed for downloads)
```
winget install Gyan.FFmpeg
```
Restart the app afterwards. If ffmpeg isn't on PATH, enter its folder in **Settings → ffmpeg folder**.

### Audio fingerprinting (optional, recommended)
Identifies downloaded songs by their sound (AcoustID → MusicBrainz). It needs two things:

1. **fpcalc (Chromaprint)**
   - Download the Windows build from https://acoustid.org/chromaprint
     (the file is called `chromaprint-fpcalc-<version>-windows-x86_64.zip`).
   - Extract it to a folder of your choice, e.g. `C:\Tools\chromaprint\` (it contains `fpcalc.exe`).
   - Either enter that folder in **Settings → Audio fingerprinting → fpcalc**, or add it to your PATH.
   - Check: **Settings** shows "found ✓" next to fpcalc. In a terminal, `fpcalc -version` prints the version.
2. **AcoustID API key** (free)
   - Log in at https://acoustid.org/new-application and register an application (any name).
   - Paste the key into **Settings → AcoustID API key**.

The key is stored in `data/config.json`, which is never committed.

### Private playlists (optional)
Export your YouTube cookies to a `cookies.txt` file and enter its path in **Settings → Cookies file**.

## How it works
- **Track** = the song. **Source** = an upload of it (it can die and be replaced). **AudioFile** = the file on disk.
- Importing a playlist snapshots every video (title, channel, length, thumbnail), so a deleted video never loses the song.
- **Names are only trusted when a database confirms them** (Deezer, iTunes, MusicBrainz, AcoustID, anime databases)
  or when you approve them. Title, artist, variant and length must all agree.
- **Variants** (nightcore, slowed, sped up, remix…) are kept separate: a nightcore upload never matches the original.
- **Editing:** click a cell. ✓ saves a guess (the database may still correct it), 🔒 saves and locks it
  (never changed automatically). Every change has history and undo.
- **Alternative names** (romaji / English / Japanese, old artist names) are collected on the **Names** page.
- **Playlists without duplicates:** files live once in `/Library`. Each playlist is published as
  1. an `.m3u8` file (relative paths) in the library,
  2. the `Grouping` / `PLAYLISTS` tag inside each file.
- All online services are rate limited and counted (**Settings → Online services**). Which services, their
  limits and what is sent: [docs/apis.md](docs/apis.md).

Recommended players: **Musicolet** or **Poweramp** (Android), **MusicBee** or **foobar2000** (PC). Sync the library folder to your phone with **Syncthing**.

## Tests
```
.venv\Scripts\python -m pytest tests
```
