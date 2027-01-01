# Open ideas (not built)

Work in progress: [matching-rework.md](matching-rework.md) (game music, `check_track` / `detect()` as stages that
don't write, the open code review points; after the full library import).
Planned: [audio-work.md](audio-work.md) (downloads beside searches, conversion to mp3, format label, even volume).

## Code
- Cleaning up legacy code by allowing to wipe the histories of songs once 

## Jobs
- **Waiting overnight** ([outages.md](../outages.md#sleep)): not yet tried whether the computer really stays awake while a
  job waits for a service.

## Searches
- **Databases that fail now and then**: planned, [catching-up.md](catching-up.md).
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
All of these build on [audio-work.md](audio-work.md). Cutting can't be taken back like the volume: keep the old file for Undo.
- **Silence at the start and end**, cut off. Measured on 120 songs (below -50 dB): at the end more than 2 s in 65, more than 5 s in 12, up
  to 16 s; at the start more than 2 s in 9. Leave about 0.5 s before and 1-2 s after, so fade-outs survive. Pauses
  inside a song stay. To test: cutting an mp3 between frames without encoding it again.
- **Talking, intros and outros of music videos:** SponsorBlock has the parts people marked as "Non-Music Section" (yt-dlp can
  read it; it sends only the first 4 characters of the video id's hash). A new service (`LIMITS`, `SERVICES`, `PRIVACY.md`). To find out first:
  how many of the library's videos have marks.
- **Recognising intros / outros without marks:** hard to do surely: a quiet intro is part of many songs. Safer as a hint: the
  file is clearly longer than its database entry, or another source of the song has the same sound without the extra part.
- **Audio check:** point out files that are damaged, cut off, nearly silent or have sound on one side only.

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
