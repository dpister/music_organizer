# Starting, closing, installing

Principles: while LibSync runs it is always visible (the window, or a tray icon when there is none, never both); one
instance; stopping takes seconds, even during a job; no console window ever flashes; nothing outside the repo,
`<library>\.libsync`, `%LOCALAPPDATA%\LibSync`, the shortcuts and one registry key. No autostart, no services.

## Processes
- **Launcher** (`python -m music_organizer` → `launcher.main`; GUI parts in `desktop.py`; tested with fakes in
  `tests/test_launcher.py`): updates yt-dlp at most once a day (`pip install -U yt-dlp[default]`, before the server
  starts), starts the server as a child (`procs.popen(keep_console=True)`: run.bat shows its log and Ctrl+C reaches it),
  holds the window and tray, restarts the server on `EXIT_RESTART` (75; not 3: Windows uses 3 for Ctrl+Break).
  Each server start gets the registry's current PATH (`launcher.server_env`), so a program installed meanwhile is found
  after Restart. Any other exit: a message box "Start it again?".
- **Server** (`server.py`, `uvicorn.Server`): `_prepare_library` (finish a move, daily backup, in-use check) before
  uvicorn starts. Shutdown `server._finish()`: `jobs.request_stop()`, wait for the worker, `http.save_usage()`, WAL
  checkpoint (a closed library is one file). Handles the Ctrl+Break uvicorn re-raises, so cleanup runs.
- **Subprocesses** only via `procs.run` / `procs.popen` (`CREATE_NO_WINDOW`).
- Routes: `POST /app/quit` (exit 0), `POST /app/restart` ("Restarting…" page polls `GET /app/health` and returns to the
  page), `GET /app/health` (`{app, pid, job, question}`).

## One instance
Lock `local_dir()\launcher.lock`. A second start talks to the running launcher (`multiprocessing.connection`, random
key, address in `launcher.json`): it brings the window back, also while the server restarts.

## Window and tray
- pywebview + WebView2 (`desktop.py`). Opens at once with "Starting LibSync…". Storage `local_dir()\webview`; size,
  place and maximized in `window.json` (default 90 % of the main screen; a place on a missing monitor is dropped).
  Icon `static/libsync.ico`; app id `LibSync.App` (`desktop.register_app`, registry key
  `HKCU\Software\Classes\AppUserModelId\LibSync.App`, written at every start).
- Pinning pins LibSync, not pythonw.exe (`desktop.set_relaunch`: `pythonw.exe "<repo>\LibSync.pyw"`, ≤ 255 characters).
- **Closing:** no job → quit. A job runs → asks in the page (`<dialog>`, answer via `pywebview.api.close_choice`; a native
  box if the page can't): *Finish in the background* (window hidden, tray icon "LibSync is finishing: …", quits when
  done) or *Stop it and quit*.
- Tray (`pystray`, menu Open LibSync · Quit LibSync) only while there is no window. Exception: a job's open question
  ([outages.md](outages.md), the [sign-in window](youtube-account.md#the-sign-in-window)), as Windows shows notifications only for a visible icon.
- **A job asks something** (`launcher._tell`, `question` of `/app/health`): `desktop.beep`; unless you are in the window,
  also a notification (a click opens LibSync) and a flashing taskbar button.
- **Fallback** (`open_in = "tab"`, Settings → "Open LibSync in", or no WebView2): a browser tab; the tray icon shows all
  the time and LibSync runs until Quit. `--no-window` opens a tab, `--no-browser` nothing (tests).
- Quit / Restart: navbar top right; they ask only while a job runs. Ctrl+C once is enough.

## Logs
`local_dir()\logs` (`logs.py`): `libsync.log` (server, rotating) and `launcher.log`. Under pythonw stdout/stderr go to the log.

## Packages
`requirements.txt` pins every package to the version the tests ran with (`tests/test_requirements.py` compares it with what is installed), so an
install next year gets the same ones. Not pinned: yt-dlp and what it needs, updated daily by the launcher; a pin would hold it back.
Its update failed on 3 days (`ytdlp_update.py`, `yt-dlp-failed.json`; one that works ends it): a banner on the Library page, not while there is no connection.
`setup.bat` updates it too (`pip install -U -r`; the pinned ones stay).
To update: `pip list --outdated`, `pip install -U <package>`, put the new version into `requirements.txt`, run the tests.

## Install, update, remove
- `setup.bat` (safe to rerun): finds Python (`py -3.14`, then `python`), makes `.venv` only if its Python is gone (a venv
  survives a moved folder), installs exactly the versions in `requirements.txt` ([Packages](#packages)), then `python -m music_organizer.install`: creates or
  repairs LibSync.lnk on the desktop (asked from Windows: OneDrive moves it) and in the Start menu, and every shortcut
  listed in `local_dir()\shortcuts.json`, via `WScript.Shell` from PowerShell. Closes unless something failed.
- Settings → App → Shortcuts: list, remove, *Make a shortcut here* (any folder). A moved shortcut isn't followed.
- `uninstall.bat` asks once, quits a running LibSync via `/app/quit` (nothing removed if it doesn't close), removes the
  registry key, the listed shortcuts and `local_dir()`. **Never the library or `.libsync`.**
- Moving the repo: run `setup.bat` in the new place.
- `run.bat`: development (console with the log).
