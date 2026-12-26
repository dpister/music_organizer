# Open ideas (not built)

Work in progress: [matching-rework.md](matching-rework.md) (game music, `check_track` / `detect()` as stages that
don't write, the open code review points; after the full library import).

## Code
- **Code names = UI words, History wiped once** (estimate: 8–10 h; without `Track` → `Song` 4–5 h). A one-off
  script (backup first, deleted after) renames tables / columns, rewrites stored values and empties History; then:
  - `Track` → `Song` (~2,800 lines: the `track` table, `track_id` in ~12 tables, `/tracks/` routes; clashes with
    the existing "song" names in `untracked` and the tag keys).
  - check → search for the database search (`check_track`, `job_check_db`, `run_check`, `db_checked_at`; ~100 lines).
  - `variant` → `version` (column, `VARIANTS`, `detect_variant`; ~230 lines; the app / tool "version" names move).
  - Stored values: `cover_source` (`youtube` / `thumbnail` / `manual`), `video_state`, action keys `video_*` /
    `source_*` (~220 lines).
  - Old-data code goes: History entries with key `legacy`, `Action.label` / `undone`, the "no mark" branches in
    `history.py`; `app.entry_preview`'s fetch for entries from before previews were kept; `title_parser.OLD_VARIANTS`
    and its cleanup.
  - [vocabulary.md](../vocabulary.md)'s code column becomes the UI word; docs follow.
  - Lost: every History entry (no Undo of earlier actions) and the files History keeps for Undo.

## Jobs
- **Multithreaded jobs.** Downloads (measured 2026-12-25, per song: video details 1.5-2 s, transfer 0.2-0.3 s, mp3
  conversion 2.6-3.4 s): convert while the next song downloads; more connections per song gain nothing. YouTube
  allows about 300 videos / hour without a sign-in (yt-dlp wiki); `LIMITS["youtube"]` has no hourly limit.
- **Failed jobs and API calls:** rules for when to repeat, when to ignore and when to ask the user. Today a download
  job goes on with the next song after "try again later" / "not a bot".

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
- A collected list of YouTube changes confirmed in one go.
- **Spotify export** (one way): playlists made there and kept in step with songs added / removed in LibSync and on
  YouTube.

## Pages
- **One playlist in pages while scrolling**, only if playlists get that long (5000 songs: 1.4 s today).
- **Simpler Actions box:** shorter names, fewer options; some only in a row's state menus or on the song page.
- **Unsure Data** only for real problems with the names (they contradict the video, the video names no artist, only in Japanese
  script), not for what the Database label says already (best guess, not confirmed, not searched).

## App
- A message when port 8765 is used by another program (today the crash box points to the log).
- An `.exe` (PyInstaller: launcher, server as `LibSync.exe --server`) with an installer (Inno Setup) replacing
  setup.bat / uninstall.bat; open: updating yt-dlp inside it, code signing.
- Not yet tried in the window: drag and drop, high-DPI scaling, first start of a fresh WebView2 storage on another PC.
