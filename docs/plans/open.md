# Open ideas (not built)

Work in progress: [matching-rework.md](matching-rework.md) (game music, `check_track` / `detect()` as stages that
don't write, the open code review points; after the full library import).

Planned: [youtube-sign-in.md](youtube-sign-in.md) (a sign-in that ended, playlists of other channels, YouTube first then
LibSync, the sign-in window).

## Code
- Cleaning up legacy code by allowing to wipe the histories of songs once 

## Jobs
- **Multithreaded jobs.** Downloads (measured 2026-12-25, per song: video details 1.5-2 s, transfer 0.2-0.3 s, mp3
  conversion 2.6-3.4 s): convert while the next song downloads; more connections per song gain nothing. YouTube
  allows about 300 videos / hour without a sign-in (yt-dlp wiki); `LIMITS["youtube"]` has no hourly limit.
- **Waiting overnight** ([outages.md](../outages.md#sleep)): not yet tried whether the computer really stays awake while a
  job waits for a service.

## Searches
- **A service that always fails** (it changed its API: no outage) looks like an outage that never ends: bulk jobs keep
  asking about it, songs become Incomplete again and again, and keep entries a complete search would have taken away.
- **An editable search pipeline** (idea for the above): the rough order of the steps is fixed (which anime song is it, then
  the music databases, ...), but each database can be edited: the requests sent, the expected response, and which of its
  fields fills which field of a song. A changed API could then be repaired without a new version. Builds on the stages of
  [matching-rework.md](matching-rework.md).

## Videos
- **No file, no sound check:** a candidate source of a song with a MusicBrainz recording could be checked through
  AcoustID.
- **Better audio:** offer "Download again" when a replacement has clearly better audio (`Source.best_abr` is stored).
- **Sources from descriptions:** links in a video's description recognised and added to the song's Sources tab.

## Files
- **Conversion in the app**, never from a lossy format to a better one (mp3 → opus): those get "Download again as
  <format>" instead. Songs whose file isn't in the format set in Settings are flagged.
- **Volume normalisation** of the files, automatic.

## Playlists
- **Spotify export** (one way): playlists made there and kept in step with songs added / removed in LibSync and on
  YouTube.

## Pages
- **One playlist in pages while scrolling**, only if playlists get that long (5000 songs: 1.4 s today).

## App
- A message when port 8765 is used by another program (today the crash box points to the log).
- An `.exe` (PyInstaller: launcher, server as `LibSync.exe --server`) with an installer (Inno Setup) replacing
  setup.bat / uninstall.bat; open: updating yt-dlp inside it, code signing.
- Not yet tried in the window: drag and drop, high-DPI scaling, first start of a fresh WebView2 storage on another PC.
