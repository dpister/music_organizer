# Open ideas (not built)

Work in progress: [review/open-points.md](../review/open-points.md) (what the reviews left open) and
[matching-rework.md](matching-rework.md) (game music, `check_track` / `detect()` as stages that don't write; after
the full library import).

## Videos
- **No file, no sound check:** a candidate upload of a song with a MusicBrainz recording could be checked through
  AcoustID.
- **Better audio:** offer "Download again" when a replacement has clearly better audio (`Source.best_abr` is stored).

## YouTube playlists
- A collected list of YouTube changes confirmed in one go.

## Pages
- **One playlist in pages while scrolling**, only if playlists get that long (5000 songs: 1.4 s today).

## Data
- **Delete the one-time fixes** in `db/migrations.py` and `db/session.py` once every library has run them
  ([migrations.md](../migrations.md)).

## App
- A message when port 8765 is used by another program (today the crash box points to the log).
- An `.exe` (PyInstaller: launcher, server as `LibSync.exe --server`) with an installer (Inno Setup) replacing
  setup.bat / uninstall.bat; open: updating yt-dlp inside it, code signing.
- Not yet tried in the window: drag and drop, high-DPI scaling, first start of a fresh WebView2 storage on another PC.
