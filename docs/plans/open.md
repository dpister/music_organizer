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
- Before the full library import: no database lock while a job is online (built), the library page (built), API usage (built; two items moved to the matching rework):
  [performance.md](performance.md).
- Later, after that import and in its own session: game music, and `check_track` / `detect()` rebuilt as stages that
  don't write. What has to change and when: [matching-rework.md](matching-rework.md).

## App
- A message when port 8765 is used by another program (today the crash box points to the log).
- An `.exe` (PyInstaller: launcher, server as `LibSync.exe --server`) with an installer (Inno Setup) replacing
  setup.bat / uninstall.bat; open: updating yt-dlp inside it, code signing.
- Not yet tried in the window: drag and drop, high-DPI scaling, first start of a fresh WebView2 storage on another PC.
