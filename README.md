# LibSync

A local-first music library for YouTube-sourced music including special handling for music that is difficult to tag, like anime songs, game OSTs, remixes and unofficial sources.
Each song is stored once, kept with consistent names and covers, and saved even when its YouTube video disappears.

## Install, update, remove (Windows)
- **Install:** install [Python 3.14](https://www.python.org/downloads/) (tick "Add python.exe to PATH"), download
  LibSync, double-click **`setup.bat`**. It makes the Python environment (`.venv`), installs the packages and
  creates the **LibSync** shortcuts on the desktop and in the Start menu (Win key, "LibSync").
- **Update:** get the new files (`git pull`), run `setup.bat` again (installs the package versions LibSync was tested with; safe to run any time).
- **Move the LibSync folder:** move it, run `setup.bat` in the new place: it repairs the shortcuts. Your library
  and its data aren't in this folder, so they aren't affected.
- **Remove:** double-click **`uninstall.bat`**. It closes LibSync, removes the shortcuts, its notification entry
  and `%LOCALAPPDATA%\LibSync` (this computer's settings, logs), then you can delete the folder. Your library
  (songs, database, covers, backups) is never touched. Deleting the folder without uninstall.bat leaves two dead
  shortcuts and `%LOCALAPPDATA%\LibSync`; your library is safe either way.
- Settings → App → Shortcuts makes or removes the shortcuts too.

## Run
The LibSync shortcut, or (for development, with the log in a console) `run.bat` or:
```
.venv\Scripts\python -m music_organizer      # LibSync in its own window (the console shows the log)
.venv\Scripts\pythonw -m music_organizer     # the same without a console window
```
- LibSync opens in **its own window** (Microsoft WebView2, part of Windows; Settings → App → "Open LibSync
  in" can make it a browser tab). Links to other sites open in your browser.
- **Closing the window quits LibSync.** While a job runs it asks: finish in the background (the window goes away,
  an icon by the clock shows LibSync is still working, and it quits when the job is done) or stop the job and quit.
  The icon by the clock appears only while LibSync runs without a window.
- **Quit / Restart:** the two buttons at the top right (they ask first only while a job runs). Ctrl+C in the console also quits (once is enough). A running
  job stops after the song it is on; that song stays as it was.
- Starting it again while it runs brings its window back.
- yt-dlp is updated once a day when LibSync starts (YouTube changes often).
- Logs: `%LOCALAPPDATA%\LibSync\logs` (`libsync.log` = the server, `launcher.log`).

## Where your data is
- **In the library**, in a hidden `.libsync` folder: the database (names, locks, history, alternative names),
  covers, the library's settings and a daily backup of the database (`backups`, the last 7 days). Copy or sync the
  library to another computer and LibSync there opens it with everything in it (first start: point it at the
  library folder).
- **On this computer**, in `%LOCALAPPDATA%\LibSync`: the folder of the library, the program paths (ffmpeg, fpcalc,
  cookies), the YouTube sign-in, the window size, usage counts of the online services, logs and unfinished downloads.
- Settings says what is only on this computer. **Open another library** switches to another
  folder; **Create another library** starts an empty one; **Move library here** moves the songs and `.libsync` to an empty folder.
- Syncing to your phone: leave `.libsync` out (Syncthing: add `.libsync` to the folder's ignore patterns). Your
  player doesn't need it, and it has a `.nomedia` file so Android's media scan skips it anyway.
- Only one computer should have a library open at a time: LibSync warns when another computer has it open.
- A folder without `.libsync\library.db` is not opened as a library without asking: LibSync asks whether to
  create a new, empty library there. On a new computer, wait until Syncthing has brought `.libsync\library.db`
  over before you choose the folder.
- If Syncthing kept two versions of the database (`library.sync-conflict-….db`), every page says so, with the
  song count of each. **Use the other one** restarts LibSync with it; **Keep this one** moves the other into
  `.libsync\backups`. Nothing is deleted either way.
- Older versions kept everything in the repo's `data` folder. The first start moves it into the library and
  renames `data` to `data.moved`: delete that folder when everything looks right.

## Setup (Windows)

### ffmpeg (needed for downloads)
Click **Download it** in the "ffmpeg wasn't found" banner, or in **Settings → Setup**. LibSync downloads
yt-dlp's ffmpeg build from GitHub (about 90 MB), checks it and keeps it in `%LOCALAPPDATA%\LibSync\tools`. No
restart needed. **Update** there gets the latest one.

Or install it yourself (`winget install Gyan.FFmpeg`, then Restart LibSync at the top right), or enter the folder of an
ffmpeg you already have in **Settings → Setup → Programs**. That setting comes first, then PATH,
then the downloaded copy.

### Audio fingerprinting (optional, recommended)
Identifies downloaded songs by their sound (AcoustID → MusicBrainz). It needs two things:

1. **fpcalc (Chromaprint)**
   - Click **Download it** next to fpcalc in **Settings → Setup** (Chromaprint's release on GitHub,
     about 2 MB).
   - Or download it yourself from https://acoustid.org/chromaprint, extract it and enter its folder in
     **Settings → Setup**, under fpcalc, or add it to your PATH.
   - Check: **Settings** shows that fpcalc is found.
2. **AcoustID API key** (free)
   - Log in at https://acoustid.org/new-application and register an application (any name).
   - Paste the key into **Settings → Setup → Recognise songs by their sound**.

The key is stored with the library (`.libsync\settings.json`), so every computer that opens it has it.

### Private playlists and 18+ videos (optional)
Export your YouTube cookies to a `cookies.txt` file (from a private browser window, then close it) and enter its path in
**Settings → Setup → 18+ videos and private playlists**. They are only used where YouTube needs a sign-in. 18+ videos also need
Deno and an age-verified account. Deno is recommended in any case: **Settings → Setup → Programs**.

### Changing your YouTube playlists (optional)
Deleting, replacing or adding videos in your YouTube playlists needs a sign-in with a Google app you register yourself
(steps in **Settings → Setup → Change your YouTube playlists**). What LibSync does with it: [PRIVACY.md](PRIVACY.md).

## How it works
- **Track** = the song. **Source** = one upload or link of it, e.g. a YouTube video (it can die and be replaced). **AudioFile** = the file on disk.
- Importing a playlist snapshots every video (title, channel, length, thumbnail), so a deleted video never loses the song.
- **Names are only trusted when a database confirms them** (title, artist, version and length must agree) or when you
  approve them. Versions (nightcore, slowed, remix…) are kept apart from the original.
- **Editing:** click a cell. The lightbulb saves a hint (searched with; a database may still correct it), the lock
  saves and locks it (never changed automatically). Every change has history and undo.
- **Alternative names** (romaji / English / Japanese, old artist names) are on the **Names** page.
- **Playlists without duplicates:** each song is stored once; playlists are `.m3u` files (relative paths) plus a
  `Grouping` / `PLAYLISTS` tag in each file.
- All online services are rate limited and counted (**Services** page): [docs/apis.md](docs/apis.md).
- How everything works in detail: [docs/README.md](docs/README.md).

Recommended players: **Musicolet** or **Poweramp** (Android), **MusicBee** or **foobar2000** (PC). Sync the library folder to your phone with **Syncthing**.

## Tests
```
.venv\Scripts\python -m pytest tests
```
