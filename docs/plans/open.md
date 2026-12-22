# Open ideas (not built)

The finished plans (app lifecycle, dead videos) are described as built in [app-lifecycle.md](../app-lifecycle.md),
[data-locations.md](../data-locations.md) and [uploads.md](../uploads.md); their full text is in git history
(`docs/plans/app-lifecycle.md`, `docs/plans/dead-videos.md`).

## Videos
- **No file, no sound check:** a candidate upload of a song with a MusicBrainz recording could be checked through
  AcoustID.
- **Better audio:** offer "Download again" when a replacement has clearly better audio (`Source.best_abr` is stored).

## YouTube playlists
- A collected list of YouTube changes confirmed in one go. (The log of every change and Undo on YouTube are
  built: [history.md](../history.md#youtube).)
- Merging two songs: direction, playlists on YouTube, History: [merge.md](merge.md).

## Performance and matching
- The performance work before the full library import is built (no write lock while online, the library page and
  the other big pages, API usage): [replay.md](../replay.md),
  [pages.md](../pages.md), [apis.md](../apis.md#kept-answers). Its plan is in git history
  (`docs/plans/performance.md`).
- **Names page, after the import** (if ~10 000 names make it take 1–1.5 s): groups loaded while scrolling, and buttons
  that answer with their group. Downsides: a button reloads the page and keeps your place, which a group not loaded
  yet can't have, so every button would answer with its group (a merge removes one, hints and counts change too:
  many cases); the window's Ctrl+F finds only the loaded groups (the page's search finds all). Measure first.
- **One playlist in pages while scrolling**, only if playlists get that long (5000 songs: 1.4 s today).
- Later, after that import and in its own session: game music, and `check_track` / `detect()` rebuilt as stages that
  don't write. What has to change and when: [matching-rework.md](matching-rework.md).

## App
- A message when port 8765 is used by another program (today the crash box points to the log).
- An `.exe` (PyInstaller: launcher, server as `LibSync.exe --server`) with an installer (Inno Setup) replacing
  setup.bat / uninstall.bat; open: updating yt-dlp inside it, code signing.
- Not yet tried in the window: drag and drop, high-DPI scaling, first start of a fresh WebView2 storage on another PC.
