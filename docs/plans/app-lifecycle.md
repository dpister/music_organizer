# Plan: starting, closing and installing LibSync

Status: steps 1 to 4 implemented (2026-12-09); steps 5 and 6 are proposals. Goal: no terminal, one obvious way to open, close and restart the app, no
hidden process left running, a shortcut made by a script, and the user's data kept with the library instead of
inside the repo.

## The principles

1. **While LibSync runs, you can always see it**: the app window in the taskbar, or (only when there is no window)
   a tray icon. Never both, never neither.
2. **One instance.** Starting LibSync while it runs brings the window back; it never starts a second server.
3. **Stopping is quick.** One Ctrl+C, Quit, or closing the window stops the app within a few seconds, even
   during a job.
4. **No windows flash.** Every program the app starts (server, ffmpeg, fpcalc, pip) starts without a
   console window.
5. **Three places, nothing else:**
   - the **repo**: the program only. It can be deleted or cloned again at any time.
   - **`<library>\.libsync\`**: your data (database, library settings, covers). It goes wherever the library goes.
   - **`%LOCALAPPDATA%\LibSync\`**: this computer's things (where the library is, settings for this computer, logs,
     the app window's WebView2 storage, the list of shortcuts that were made).
   Plus the shortcuts, which are listed in that last folder, and one registry key: LibSync's name and icon for
   Windows notifications (`HKCU\Software\Classes\AppUserModelId\LibSync.App`, written at every start by
   `desktop.register_app`). No autostart, no services.

## Why Ctrl+C takes several presses today

- The job worker ([jobs.py](../../music_organizer/services/jobs.py) `_executor`) is a regular thread. Python waits
  for it at exit, so a running job (e.g. checking 200 songs) blocks shutdown until it is finished.
- Jobs mostly sleep inside the rate limiter (`time.sleep` in [http.py](../../music_organizer/metadata/http.py)
  `acquire` and the retry loops), and nothing can wake those sleeps.

---

## Step 1: Jobs can be stopped, and stopping is quick (done)

Built as planned, plus: the worker is a daemon thread with its own queue instead of a `ThreadPoolExecutor`, so a
job that doesn't stop in time can never keep the process alive. `JobCancelled` is a `BaseException`, so the
`except Exception` around provider calls doesn't swallow it. A yt-dlp download stops mid-file (progress hook).
Stopping is only triggered by the real server (Ctrl+C, Quit, Restart), never by the app's lifespan, because tests
start and stop the app for every test.

- `jobs.py`: one `threading.Event` per job and one for the whole app (`jobs.stopping`).
  - `JobContext.progress()` and `track_scope()` raise `JobCancelled` when either is set. A job stops after the
    song it is on; work is committed song by song, so nothing is left half-written.
  - `jobs.cancel(job_id)` (one job) and `jobs.stop_all()` (shutdown).
  - A cancelled job ends with status `cancelled` and "Stopped after N of M songs" (`_run`).
  - Song jobs: songs not reached stop showing "Checking…" (already done by `submit_tracks`' `finally`).
- `http.py`: every `time.sleep` becomes `jobs.stopping.wait(...)` (or a shared `http.sleep()` that raises
  `JobCancelled` when stopping), so a wait for a rate limit ends at once.
- Jobs panel: a ✕ Stop button per running/queued job (`ACTION_LABELS["job_stop"]`). Queued jobs are simply skipped.
  This also covers the TODO "long running operations should be cancellable".
- Shutdown (lifespan exit): `jobs.stop_all()`, wait up to ~5 s for the worker, `http.save_usage()`,
  `PRAGMA wal_checkpoint(TRUNCATE)` (the database is one consistent file when the app is closed: matters
  for step 5), then exit.
- Result: one Ctrl+C in the terminal is enough.

Tests: a job that loops over songs stops on `cancel`; a wait in `http.acquire` ends on `stopping`; a queued job
that is cancelled never runs; `wait_idle` still works.

## Step 2: Launcher + server, no console, Quit/Restart in the navbar (done)

Built as planned, with these differences:
- Restart exit code is **75**, not 3: Windows ends a process with 3 on Ctrl+Break.
- The server handles the Ctrl+Break that uvicorn raises again after shutting down (otherwise Windows' handler ends
  the process before the cleanup).
- `python -m music_organizer.server` runs the module as `__main__`; it runs the imported copy instead, so Quit and
  Restart reach the running server.
- The server child shares the launcher's console (`procs.popen(keep_console=True)`): run.bat shows the log and
  Ctrl+C reaches it. Under `pythonw` it has no console anyway, so no window flashes.
- yt-dlp is updated **before** the server starts (not after the window opens): updating a package the server has
  half imported is risky. At most once a day, so the delay is rare.
- Already part of step 3: starting it while it runs only opens the browser (`/app/health`).
- Not done: the pipe messages (`open-window`, `job-running`) — they belong to steps 3 and 4.

### Two processes
- **Launcher** (`python -m music_organizer`, later the .exe): small, no web server. It starts the server, the app
  window (step 4) and the tray icon (step 3), and restarts the server when asked.
- **Server** (`music_organizer.server`): what `__main__.py` is today, but with `uvicorn.Server(config)` instead of
  `uvicorn.run`, so a route can stop it (`server.should_exit = True`).
- They talk through the server's exit code and a pipe:
  - exit code 0 = quit, 3 = restart (the launcher starts the server again), anything else = crash (the launcher shows
    the tray icon with "LibSync stopped unexpectedly: Open log / Start again").
  - The server writes one-line messages to the launcher on a pipe: `open-window`, `job-running <label>`,
    `idle` (used by steps 3 and 4).

### No console, no flashing windows
- `music_organizer/procs.py`: `run()` / `popen()` wrappers that always pass `creationflags=CREATE_NO_WINDOW`
  on Windows. **Every subprocess goes through it** (new rule in AGENTS.md, like `metadata/http.py` for online
  calls): fpcalc ([fingerprint.py](../../music_organizer/metadata/fingerprint.py)), Explorer ("Show in folder" in
  `app.py`), the server child, pip.
- yt-dlp starts ffmpeg itself: check (with a real download from the windowless app) that no window flashes. If
  one does, fix it through yt-dlp's options or a patch of its `Popen`.
- The shortcut starts `pythonw.exe` (no console). `run.bat` stays for development: `python.exe`, visible console.
- **Log file**: `%LOCALAPPDATA%\LibSync\logs\libsync.log` (rotating, ~5 × 1 MB). uvicorn's log config and the
  `traceback.print_exc()` in `jobs._run` write there; with `python.exe` (run.bat) they also go to the console.
  Under `pythonw` `sys.stdout`/`stderr` are `None`: set them to the log before anything prints.
- yt-dlp update (today in `run.bat` on every start): the launcher runs `pip install -U yt-dlp` hidden, at most once a
  day, after the window is open. The next start uses the new version (or: "yt-dlp was updated: Restart" in the
  jobs panel).

### Navbar
- Top right: two icon buttons, **Restart** and **Quit** (`I.app_restart`, `I.app_quit`; the name shows on hover).
  They act at once, unless a job is running (the jobs panel marks it: `.running-job`): then they ask through
  `data-confirm` and the question names the job.
- Left of them: show / hide the jobs panel (`I.jobs_hide`, `I.jobs_show`; your choice is remembered in the
  browser's `localStorage`, `html.jobs-off`; never chosen: hidden in a window narrower than 1440px). Hidden, the
  page takes its room, and a red dot on the button says a job is running.
- `POST /app/quit`: answers with a "LibSync is closed" page, then stops (step 1 shutdown) with exit code 0. The
  launcher then closes the app window (step 4), so in the normal case you don't even see that page.
- `POST /app/restart`: answers with a "Restarting…" page that polls `GET /app/health` and goes back to the page
  you were on (same scroll-keeping rule as other forms). Exit code 3.
- `GET /app/health`: `{"app": "LibSync", "version", "pid"}`: used by the restart page and by the single-instance
  check.

Tests: the routes call a stub instead of stopping the test server; `procs` always passes the flag (monkeypatched
`subprocess.Popen`).

## Step 3: Tray icon only without a window, one instance (done)

Built as planned, with these differences:
- The launcher logic is `launcher.py` (testable with a fake window, tray and server: tests/test_launcher.py); the
  GUI parts are `desktop.py`. `__main__.py` only calls `launcher.main`.
- One instance: the lock is `%LOCALAPPDATA%\LibSync\launcher.lock`. A second start talks to the **launcher**
  directly (a local `multiprocessing.connection` with a random key, address in `launcher.json`), not through the
  server: it works while the server restarts too. No pipe between server and launcher was needed: the launcher
  reads the running job from `/app/health` (now with `job`), and Quit/Restart are the server's exit codes.
- Tray menu: Open LibSync · Quit LibSync (Quit stops the job). No separate "Quit when done": that is what
  closing the window during a job already does.
- A server crash asks in a message box "Start it again?" (Yes/No) instead of a tray menu: a crash should be seen.
- Not done: the message for a port used by another program (the crash box says to look in the log, which says it).

### Tray icon (`pystray`, uses the Pillow we already have)
Shown **only while the server runs and no app window is open**:
- Window closed while a job runs: the icon appears, tooltip "LibSync is finishing: Checking 12/40". Menu: Open
  LibSync · Stop the job and quit · Quit when done. When the job ends, the app quits and the icon disappears
  (a Windows notification says "LibSync finished *Checking 40 songs* and closed").
- No app window possible (WebView2 missing, or "Open LibSync in: a tab" chosen): the icon is shown all the time,
  with Open LibSync · Quit (step 4).
- The server crashed: the icon appears with Start again · Open log · Quit.
- Window open: no icon (`icon.visible = False`).

### One instance
- The launcher takes a lock (`%LOCALAPPDATA%\LibSync\running.lock`, held open while it runs, so it is free again
  if the process dies) and checks `GET /app/health` on port 8765.
- If LibSync is already running: send it `open-window` (`POST /app/open-window` → the server passes it to its
  launcher through the pipe) and exit. Clicking the shortcut always brings you back to the running app.
- If port 8765 is used by something that is not LibSync: a Windows message box ("Port 8765 is used by another
  program") instead of a silent failure. (Later: a free port, stored for the session.)

## Step 4: The app window (done)

Built as planned. Details that came up:
- The window opens at once with "Starting LibSync…" and loads the app when the server answers.
- Closing during a job asks in the page (a `<dialog>` in base.html, answer through `pywebview.api.close_choice`);
  if the page can't (still loading), a native OK/Cancel box asks "finish in the background?".
- Size and place are saved in `%LOCALAPPDATA%\LibSync\window.json` (maximized too); the default fits 90 % of the
  main screen, and a place on a monitor that is gone is dropped.
- The icon is `static/libsync.ico` (a disc, drawn with Pillow; `libsync.png` is the same picture).
- `--no-window` opens a browser tab; `--no-browser` opens nothing (tests).

A native window through **pywebview**, drawn by **WebView2**. WebView2 is the part of Windows that shows web pages
inside apps, a separate component from the Edge browser: removing Edge normally leaves it installed (it is on this
PC). No browser is needed.

### Tried on this PC (2026-12-09, Python 3.14.3, throwaway venv, `pythonw.exe`)
- `pip install pywebview` → pywebview 6.2.1, pythonnet 3.2.1, clr_loader, bottle, proxy_tools, cffi: plain wheels,
  installed without problems on 3.14. Renderer `edgechromium` (WebView2 158).
- The window opens in under 1 s, loads a page from a local HTTP server, and runs JavaScript (`evaluate_js`).
  No console under `pythonw.exe`.
- Closing it with the ✕ (a real `WM_CLOSE`): the `closing` event fires (the close can still be cancelled
  there), then `closed`, then `webview.start()` returns.
- On close while a job runs: cancel the close and hide the window; show it again later (tray "Open"); the next
  close then really ends it. Works.
- A `pystray` tray icon runs next to it (`icon.run_detached()`, pywebview owns the main thread), and can be
  shown and hidden at any time.
- Own window/taskbar icon: set the `.ico` on the native form (`window.native.Icon`) and
  `SetCurrentProcessExplicitAppUserModelID("LibSync.App")`, so the taskbar shows LibSync and not Python.
- `OPEN_EXTERNAL_LINKS_IN_BROWSER` is on by default: links with `target="_blank"` open in your default browser.
  All 17 links to other sites in the templates already have it.
- Folder picker: `window.create_file_dialog(webview.FileDialog.FOLDER)` (used in step 5).

### How it fits
- The **launcher process holds the window** (pywebview needs the main thread; the tray runs detached next to
  it). The server stays a separate child process (step 2), so a server restart keeps the window: it shows
  "Restarting…" and reloads.
- `webview.create_window("LibSync", "http://127.0.0.1:8765", width, height)` with `private_mode=False`,
  `storage_path=%LOCALAPPDATA%\LibSync\webview` (WebView2's cache and storage live there). Window size and position are
  saved in the computer settings on close, restored on start.
- **Closing (✕)**:
  - no job → the app quits (server stopped as in step 1);
  - a job runs → a question in the window: "*Checking 12/40* is still running." **Finish in the background**
    (window hidden, tray icon shown, the app quits when the job ends) · **Stop it and quit** · Cancel.
- **Quit** (navbar or tray) closes the window as well. **Open** (tray, or starting LibSync again, step 3) shows
  and focuses the hidden window.
- Rule for templates (AGENTS.md): **a link to another site gets `target="_blank"`**, so it opens in your
  browser and not inside the app window.
- Page ↔ launcher: pywebview's `js_api` gives the page `window.pywebview.api.<fn>()` for the things only the
  window can do (folder picker, "Show in folder" could stay on the server). Pages check for `window.pywebview`, so
  they still work in a normal browser.
- Dependencies: `pywebview` (pulls in pythonnet and clr_loader; they use the .NET Framework 4.x built into Windows)
  and `pystray`. PyInstaller has hooks for pywebview, so this carries over to the .exe.

### Fallbacks
- WebView2 missing (it can be removed separately; the launcher checks for it in the registry, or the window fails to
  start): open http://127.0.0.1:8765 as a tab in the default browser (`webbrowser.open`). Closing a tab can't be
  detected, so the app then runs until Quit (navbar or tray) and **the tray icon is shown all the time**. A
  message in the jobs panel says how to get the window back: install the WebView2 Runtime from Microsoft.
- Settings → This computer → "Open LibSync in": App window (default) / a tab in my browser.
- Running from `run.bat` (development): same window, plus the console with the log. `--no-window` opens a tab
  instead (handy for testing in the browser's DevTools; WebView2 also has DevTools: `webview.start(debug=True)`).

### Still to check while building it
- Drag and drop, file inputs (Upload my own Cover), `<dialog>` (data-confirm) and keyboard shortcuts in the window:
  all standard Chromium, expected to work; try each once.
- First start of a fresh `storage_path` on another PC (WebView2 creates it; nothing to click through expected).
- High-DPI scaling of the window (WinForms DPI awareness).

## Step 5: Your data goes with the library (done)

Built as below, with these differences (code: `config.py`, `services/library_dir.py`, `server._prepare_library`):
- `get_data_dir()` was not split: it now *is* the library's data (`<library>\.libsync`), and `config.local_dir()`
  is this computer's folder. Computer fields are listed in `config.COMPUTER_FIELDS` (no field metadata).
- The library folder is shown at the top of **This library** (it is the library), the AcoustID key too.
- The move of `data/` runs in the server before uvicorn starts (the database isn't open yet), not in the launcher.
  If it fails, nothing is changed and LibSync doesn't start: the server exits with `EXIT_DATA_MOVE_FAILED` (76)
  and the launcher shows why (log: `libsync.log`). It never silently keeps using `data/`.
- 🚚 Move library always copies (no same-drive rename), checks the database copy, switches and restarts; the
  restarted server then deletes the old files that have a same-size copy in the new place (others stay) and
  empty folders, Syncthing's `.stfolder` marker first (Syncthing then stops instead of sending the removals to
  the phone). The old library folder itself stays, with `desktop.ini` / `Thumbs.db` (they belong to the folder,
  e.g. Windows' Music folder, and are not moved). The move job, still "running" in the copied database, is ended
  as done at that start. A stopped or failed copy removes what it copied.
- Folder picker: pywebview's dialog in the app window; in a browser tab the folder is typed (no tkinter).
- Welcome page: one folder field. A folder with `.libsync` opens that library; any other starts a new one.
- In-use marker: `{computer, pid, since, last_seen}`, heartbeat every minute; older than 3 minutes = stale
  (crashed or asleep) and ignored. "Open it here anyway" takes it over.

### Where things go
| Today in repo `data/` | Moves to | Why |
|---|---|---|
| `library.db` (+ `-wal`, `-shm`) | `<library>\.libsync\library.db` | your work: names, locks, aliases, history |
| `covers/` | `<library>\.libsync\covers\` | belongs to the songs |
| `config.json`: library settings (file names, folder template, playlist folder, audio format, categories, noise words, anime names, AcoustID key) | `<library>\.libsync\settings.json` | same rules on every computer |
| `config.json`: this computer (ffmpeg folder, fpcalc, cookies file, cookies from browser, "Open LibSync in", window size) | `%LOCALAPPDATA%\LibSync\settings.json` | paths differ per computer |
| `config.json`: `library_root` | `%LOCALAPPDATA%\LibSync\settings.json` | the pointer to the library: it can't live inside it |
| `api_usage.json` | `%LOCALAPPDATA%\LibSync\` | daily limits count per computer/IP |
| `staging/` | `%LOCALAPPDATA%\LibSync\staging\` | temporary downloads; must not sync |

- `get_data_dir()` is split into `library_data_dir()` (`<library>\.libsync`) and `local_dir()`
  (`%LOCALAPPDATA%\LibSync`). Each current caller picks the right one (database, covers → library; usage, staging →
  local). `MUSIC_ORGANIZER_DATA` stays as the override the tests use (both point into the temp dir).
- `Config` stays one object for the code; `load_config` / `save_config` read and write the two files, each field
  marked as `library` or `computer` (field metadata). Keeps `name_rules_version` migrations working.
- `.libsync\.nomedia` (Android media scanners skip the folder) and the folder is marked hidden. Covers are
  already in the audio tags, so a player that shows them misses nothing.

### Syncing the library (to the phone, or between computers)
- Phone: the `.libsync` folder should be excluded in the sync tool (Syncthing `.stignore`, etc.). The Settings
  page says so next to the library folder. Paths in the `.m3u8` files don't change.
- Two computers: SQLite must not be open on both at once, and a synced database that is open can conflict.
  - `.libsync\in-use.json` = {computer, since, last_seen} (updated every minute while running, removed on quit). At
    start, if another computer has it and `last_seen` is recent: "LibSync is open on DESKTOP-X. Opening it here as
    well can lose changes." Open anyway / Cancel.
  - The checkpoint at shutdown (step 1) leaves only `library.db`, so a closed library syncs as one file.
- **Backups**: once a day the app makes `.libsync\backups\library-YYYY-MM-DD.db` (SQLite backup API; keep the last
  7). The database is the only copy of your work, and a sync conflict could otherwise lose it.

### Moving existing data (once, automatic)
In the launcher, before the server starts (the database is not open then):
1. If `%LOCALAPPDATA%\LibSync\settings.json` doesn't exist but repo `data/config.json` does: read `library_root`.
2. Copy `library.db` (through the SQLite backup API, not a file copy, so `-wal` content is included), `covers/` and the
   library settings to `<library>\.libsync\`; the computer settings, usage and the pointer to `%LOCALAPPDATA%`.
3. Check: open the copy, `PRAGMA integrity_check`, same number of songs.
4. Rename repo `data/` to `data.moved/` (not deleted: AGENTS.md "never delete user files"). The jobs panel says
   "Your data now lives in <library>\.libsync. The old copy is in data.moved: delete it when you're happy."
5. If any step fails: nothing changes, the app keeps using `data/` and says why.

### Settings page
Two sections instead of one list:
- **This library** (saved in the library, same on every computer): audio format, file names, playlist folder, name
  detection, AcoustID key.
- **This computer**: library folder, ffmpeg, fpcalc, cookies, "Open LibSync in". Plus "Data folder: … (Open)",
  "Log: … (Open)", and the shortcut buttons (step 6).

**Library folder** is no longer a text field (today changing it only changes the setting: every song's path is
relative to it, so all files would look missing). Instead it shows the folder and three buttons:
- **📂 Open another library…**: choose a folder. With a `.libsync` inside: switch to it. Empty: start a new
  library there. Saves the pointer and restarts (step 2): the database is opened once per run.
- **🚚 Move library…**: choose an empty folder; a job moves every file and `.libsync` there (same drive: one
  rename; else copy, check, delete the old copy), then switches and restarts. Asks with `data-confirm` first.
- **Show in Explorer**.
- Folder picker: in the app window, `window.pywebview.api.pick_folder()` (pywebview's folder dialog, step 4); the
  page sends the chosen path to the server. In a browser tab (fallback) a page can't get a path: the folder is
  typed in, or the server opens the Windows folder dialog (`tkinter.filedialog`).

### First start on a new computer
No `%LOCALAPPDATA%\LibSync\settings.json` and no repo `data/`: a welcome page instead of the library:
"Where is your library?" → **Use an existing library** (a folder with `.libsync`, e.g. one synced from the other
computer: everything is there) or **Start a new library** (default `Music\LibSync Library`). Then the computer
settings (ffmpeg, fpcalc), with "found ✓" where they are on PATH.

## Step 6: Setup, shortcuts and removal (done)

Built as below (`setup.bat`, `uninstall.bat`, `music_organizer/install.py`), with these differences:
- The icon is not made by install: `static/libsync.ico` is in the repo (step 3).
- A venv keeps working when the repo folder is moved (Windows' venv `python.exe` reads `pyvenv.cfg`, `pip` is run as
  `python -m pip`): setup.bat makes it again only when its Python is gone, and always reinstalls the packages.
- setup.bat looks for Python with `py -3.14`, then `python`.
- uninstall.bat asks once ("Remove LibSync from this computer?"); a running LibSync is closed through `/app/quit`
  without a second question, and nothing is removed if it doesn't close.
- Shortcuts don't carry the app id (WScript.Shell can't set it); the window sets it itself (`desktop.register_app`).

### `setup.bat` (run once after cloning; safe to run again)
1. Creates `.venv` if missing (or if it doesn't work, e.g. after the folder was moved: a venv holds absolute paths)
   and installs `requirements.txt`.
2. Runs `.venv\Scripts\python -m music_organizer.install`, which:
   - makes `music_organizer\static\libsync.ico` from the PNG logo (Pillow; also used by the tray and the window);
   - creates or fixes **LibSync.lnk** on the desktop and in the Start menu (`Programs\LibSync.lnk`: Win key →
     "LibSync"). Target `.venv\Scripts\pythonw.exe -m music_organizer`, working folder = the repo, icon = the
     .ico, description "LibSync (<repo path>)". Made through Windows' built-in `WScript.Shell` COM object from a
     PowerShell call (`procs`), so no extra Python package.
   - The desktop location is asked from Windows (`[Environment]::GetFolderPath('Desktop')`), never assumed to be
     `~\Desktop`: OneDrive often moves it.
   - Existing `LibSync.lnk` files in those two places are pointed at this repo instead of duplicated (after a move,
     running setup.bat again repairs them).
   - Writes the list of shortcuts it made to `%LOCALAPPDATA%\LibSync\shortcuts.json`.
3. Closes when it is done (it stays open with the messages only when something failed).

Settings → This computer → Shortcuts lists the shortcuts LibSync made, each with its own remove button, and
**Create new shortcut** (a typed or chosen folder, **Make a shortcut here**) adds a LibSync.lnk anywhere. A shortcut
is moved by making it in the new place and removing the old one (one moved by hand isn't followed). setup.bat makes
the desktop and Start menu ones and repairs every listed one, wherever it is.

### `uninstall.bat`
- Asks to quit LibSync if it is running (`/app/quit`).
- Removes the registry key `HKCU\Software\Classes\AppUserModelId\LibSync.App` (notification name and icon).
- Removes the shortcuts listed in `shortcuts.json` (only those: the m3u8-marker rule), then
  `%LOCALAPPDATA%\LibSync` (computer settings, logs, WebView2 storage, staging).
- **Never touches the library or `.libsync`**: it says "Your library and its data stay in <library>. Delete that
  folder yourself if you want them gone." After that, deleting the repo leaves nothing behind.
- If the repo is deleted without uninstall.bat: what is left is two dead shortcuts (Windows offers to delete them
  when clicked) and `%LOCALAPPDATA%\LibSync`. Your data is safe in the library either way.

### Moving the repo
Move the folder, run `setup.bat` in the new place: it rebuilds the venv and repairs the shortcuts. The library
and its data are not affected (they are not in the repo any more).

## Later: an .exe
PyInstaller builds the launcher into `LibSync.exe`; the server runs as `LibSync.exe --server` (same file).
Everything above carries over unchanged; an installer (e.g. Inno Setup) takes over the job of setup.bat /
uninstall.bat and shows up in Apps & features. Still open then: updating yt-dlp
inside an .exe, code signing (SmartScreen warnings).

## Order and size

| Step | What you get | Mostly touches |
|---|---|---|
| 1 | One Ctrl+C stops the app; ✕ Stop in the jobs panel | `jobs.py`, `http.py`, `_jobs.html` |
| 2 | No console, log file, Quit/Restart in the navbar | `__main__.py`, new `server.py`, `procs.py`, `app.py`, `base.html` |
| 3 | Tray icon without a window, one instance | launcher, `pystray` in requirements |
| 4 | App window (pywebview + WebView2); closing it closes the app | launcher, `pywebview` in requirements, Settings |
| 5 | Data in the library; Settings in two parts; move/open library; welcome page | `config.py`, `db/session.py`, every `get_data_dir` caller, `settings.html`, `app.py` |
| 6 | setup.bat, shortcuts, uninstall.bat | new `install.py`, `setup.bat`, `uninstall.bat`, `run.bat` |

Each step works on its own. Step 5 is the largest and the only one that moves user data: take a manual copy of
`data/` before running it the first time.

## Docs to update along the way
- AGENTS.md: Run section (setup.bat / shortcut / run.bat for development), data locations (no more `data/`),
  "every subprocess goes through `procs.py`", the launcher/server split in Layout.
- README.md: install, update, uninstall; where the data is; excluding `.libsync` from phone sync.
- docs/song-states.md: the job ✕ Stop action (a cancelled check leaves the song as it was before the check).
- TODO.txt: "closing / restarting the app gracefully", "long running operations should be cancellable", "move data
  into library so it's syncable", "configuration stuff syncable".
