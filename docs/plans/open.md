# Open ideas (not built)

The finished plans (app lifecycle, dead videos) are described as built in [app-lifecycle.md](../app-lifecycle.md),
[data-locations.md](../data-locations.md) and [uploads.md](../uploads.md); their full text is in git history
(`docs/plans/app-lifecycle.md`, `docs/plans/dead-videos.md`).

## Videos
- **Scheduled yt-dlp video check without a sign-in:** a daily batch of the videos checked longest ago (e.g. 30), for
  country blocks and 18+ of songs outside playlists. Decided 2026-12-21: not needed; signed in, the daily account
  check covers deleted, private and 18+ videos, and the rest shows at a download.
- **Test cookies** button (reads one known 18+ video: works / not age-verified / expired) and a banner for expired
  cookies instead of a per-download message.
- **No file, no sound check:** a candidate upload of a song with a MusicBrainz recording could be checked through
  AcoustID.
- **Better audio:** offer "Download again" when a replacement has clearly better audio (`Source.best_abr` is stored).

## YouTube playlists
- A collected list of YouTube changes confirmed in one go. (The log of every change and Undo on YouTube are
  built: [history.md](../history.md#youtube).)
- Merging two songs: direction, playlists on YouTube, History: [merge.md](merge.md).
- Short write transactions (no database lock while a job is online): [database-lock.md](database-lock.md).

## App
- A message when port 8765 is used by another program (today the crash box points to the log).
- An `.exe` (PyInstaller: launcher, server as `LibSync.exe --server`) with an installer (Inno Setup) replacing
  setup.bat / uninstall.bat; open: updating yt-dlp inside it, code signing.
- Not yet tried in the window: drag and drop, high-DPI scaling, first start of a fresh WebView2 storage on another PC.
