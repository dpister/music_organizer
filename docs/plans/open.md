# Open ideas (not built)

Work in progress: [matching-rework.md](matching-rework.md) (game music, `check_track` / `detect()` as stages that
don't write, the open code review points; after the full library import). Then one complete search of the library, and the [clean-up](#code).

## To try by hand
Built and tested, but not yet seen in real use:
- **A download from YouTube** as opus and as mp3 with *Normalize* on, and *Re-download as* the other type.
- **A bulk download beside a bulk search,** with the page open.
- **A full search on a bad evening** (databases that fail now and then): how many songs stay *Incomplete*, and do they follow ([collector.md](../collector.md)).
- **Waiting overnight** ([outages.md](../outages.md#sleep)): whether the computer really stays awake while a job waits for a service.
- **In the window:** drag and drop, high-DPI scaling, the first start of a fresh WebView2 storage on another PC.

## Code
- **Old code clean-up, with a wipe of the History** (after the [matching rework](matching-rework.md), which needs a complete search of the
  library anyway; decided 2027-01-01). Most entries are converted ones from before the History was rebuilt (2,164 of 2,195 on 2027-01-01), and the code that
  reads them can only go when they do.
  1. You: search the whole library, retry what is *Incomplete*, review, quit LibSync.
  2. Back up `library.db`, then delete every History entry and the files kept for them; covers without a `cover_source` (16) get `youtube`.
  3. Drop the columns `ChangeLog.undone` and `track.db_reset`.
  4. Take out with tests and docs: the `legacy` branches of `history.py` (`same()`, `_put_back`, the video label of `undo_problem`, the labels `legacy` and
     `cover_thumbnail`, `undone_by > 0`, `action_id is None`), the `.m3u8` clean-up, "hinted before that was kept" in `naming.py`, the fallbacks of
     `verified.py`, the entry-preview route, `is_thumbnail` with an empty source. `_add_missing_columns` stays.
  - The History is also read by `naming.category_is_guess` and `aliases._songs_named_through`: check what they lose.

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
These run [beside the job](../jobs.md#work-beside-the-job). Cutting can't be taken back like [normalizing](../files.md#normalizing): keep the old file for Undo, and measure the
loudness after the cut.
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
