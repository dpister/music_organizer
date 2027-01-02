# Actions and their side effects

What each action changes in the five parts of a [song state](states.md). Video and source actions:
[sources.md](sources.md). Merge: [duplicates.md](duplicates.md). Stop / Quit: [jobs.md](jobs.md). Names and icons:
`app.ACTIONS`; where the buttons are and which ask first: [ui.md](ui.md).

Code: `app.py` (`run_check`, `reject_entry`, `drop_entry`, `can_approve_db`, `fill_data`, `reset_song`, `SONG_ACTIONS`,
`run_song_action`), `services/matching.py` (`check_track`, `approve`, `unapprove`, `mark_not_found`, `remove_entry`,
`forget_wrong_entries`, `judge_data`, `redetect_cover`). Tests: `tests/test_app.py`, "song states".

"Names back to the video" below always means: automatic fields only; hints and locks stay. Outside a search it is only the
cleaned-up video title in the library's spelling: **nothing is looked up except by Search DB** and what starts one (an
import, another video).

## Database
### Search DB (`app.run_check`, the only search of one song)
DB approved: skipped. Otherwise:
1. Names back to the video, here with the anime databases (`naming.start_from_video(lookup=True)`).
2. Search ([order](matching.md#order-of-a-search)), wrong entries left out → Database, Unsure DB, Not in DB
   or [Incomplete](states.md#incomplete).
3. Data: match → entry's names replace automatic fields, correct hints, judged. Unsure DB + names fit the video → entry's
   names as best guess (`_apply_entry`), Unsure Data. Unsure DB + video contradicts, or Not in DB → video's names (anime info
   still filled in), Unsure Data.
4. Cover: automatic cover = entry's for Database, else thumbnail. A song without a cover gets the thumbnail also when the
   entry has none (not with No Cover).
5. Audio file renamed and retagged, embedded cover replaced.
6. Databases unreachable: nothing changes ([what counts](states.md#database)).

The History gets one entry for the whole search: the net change, not the reset and refill separately ([history.md](history.md)).

For every song hinted or locked since its last search: the filter *Unsearched hints / locks*
([ui.md](ui.md#library-filters)), select all, Search DB.

### Use found DB Entry (Unsure DB)
Re-runs the check with `accept=<db_id>`: the entry is read by id (not searched) and counts as a match, even where the
video says otherwise. Data approved. Nothing else searched.

### Add own DB Entry
A Deezer track, MusicBrainz recording or Apple Music song link (`musicdb.entry_from_link` / `fetch_entry`,
`check_track(own=...)`). Only that entry is judged; it is **never discarded**.
- Same checks as a found entry: title, artist, version, length, [fits the video](matching.md#fits-the-video).
- Downloaded song: if AcoustID is sure the file is another artist's recording or another song of the same artists,
  the entry is doubted. MusicBrainz entries compare by recording id; Deezer/Apple by artist and title, with the
  fingerprint-vs-video rules (alternative names count; across scripts the artist decides).
- Pass → Database. Fail → Unsure DB with the reason; names stay the video's unless only length/version is in doubt (best guess).
- Ends a DB approval; removes a wrong mark of that entry. An unreadable link changes nothing.

### Approve DB
"I am done searching." Only for Search DB, Not in DB and Incomplete (`app.can_approve_db`; also from the selection bar): a
found entry is used, removed or marked wrong instead. Only `user_approved` changes: names, an entry from an earlier search,
the search logs and the Data stay. Searches skip the song until *Add own DB Entry*, *Use found DB Entry* or *Remove DB
approval*.

### Remove DB approval
The label the last search gave is back.

### Remove DB Entry / Mark wrong DB Entry (songs with an entry)
- Database: Search DB. *Mark wrong*: also added to `db_rejected`, the next search leaves it out.
- Names back to the video; a year the entry gave is removed. The [automatic values](fields.md#automatic-values) of hinted
  and locked fields too.
- Unsure Data; Data and DB approvals dropped. Automatic cover → thumbnail (none to be had: Missing Cover).
- `app.reject_entry` (mark) / `drop_entry` (remove). *Mark wrong* from the selection bar: `app.job_bulk_wrong`.
- *Remove DB Entry* is only on the song page.

### Forget wrong DB Entries (song page; the Library links there: *Show wrong DB Entries*)
List emptied (or one entry, from the song page) → Search DB (the last search left them out). Nothing else.

## Data
### Automatic Data (`app.fill_data`)
Every hint makes way for the field's [automatic value](fields.md#automatic-values), as by its reset. Nothing is asked online.
- Offered only for songs with a hint. Locks stay. A year you gave stays when the song has no entry (only an entry has one).
- A Data approval is dropped if a name changed.

### Approve Data / Remove Data approval
Data counts as fine / orange again, whatever is [verified](states.md#data). Nothing else. The approval is also dropped when a later search judges differently
and by every action that removes the entry.

## Cover
Only the cover (and the one in the file) changes.
- **Automatic Cover** (`matching.redetect_cover`): entry's cover while matched, else thumbnail. Nothing searched; a picture
  LibSync still has isn't loaded again ([files.md](files.md#covers)).
  Offered only while the cover isn't that one (`matching.cover_not_automatic`). The picture can't be loaded (no internet
  connection, or cover images don't respond): the cover stays, the message says so; a thumbnail doesn't take the place of an
  entry's cover that couldn't be loaded.
- **Keep File Cover / Keep Thumbnail** (`matching.keep_cover`; only on a File Cover / Thumbnail): the same picture as My Cover.
- **Upload my own Cover:** My Cover (Actions box: one image for all selected).
- **No Cover** (not where you chose it already). Asks first; Automatic Cover also asks when it would replace your own cover.

## Video
**Mark as local only / Remove local only mark** (`app.mark_local_only`): sets / clears `Track.local_only`. Only for songs with
an audio file; sources, names, LibSync playlists and the other parts stay. Reset Song ends it too. Signed in, the
confirmation has an unticked box (`ask_local_only`, `job_local_only`: YouTube first): remove its videos from the YouTube
playlists / add its video to those of its playlists that don't have it (at the end).

## Audio File
**Download:** Audio File changes. Not in DB → Search DB if an AcoustID key is set (the next search listens). Nothing is
searched; songs with an entry keep their state.
**Re-download** (song page, `job_download(again=True)`): replaces the file. What Undo needs of the old one: [history.md](history.md#kept-covers-and-files-this-computer).

With the label [Format](states.md#audio-file), for one or many songs (`{type}`: the library's [file type](files.md#file-types)). All three change only the Audio File;
entry, names, cover, sources and playlists stay, the fingerprint is taken again.
- **Convert to {type}** (`job_convert`, audio lane, offline): from a copy in staging, so the song's file stays free meanwhile. Not for an mp3. A song whose
  file was replaced meanwhile is left out. Asks first (`app.ask_file_type`). On the song page beside Re-download, greyed out for a file of the right type.
- **Re-download as {type}** (`job_download(again=True)`): greyed out without a working video. Asks first, and says so when the file's sound isn't from the song's video
  (`AudioFile.source_id`): it may sound different.
- **Restore {type} file**: the Undo of what gave the song the other type (`file_types.restorable`), while the old file is
  [kept](history.md#kept-covers-and-files-this-computer); only if that entry changed nothing but the file.

## Song
### Reset Song (`app.reset_song`)
As if just imported and never searched: no entry, no wrong entries, no hints/locks/approvals, names from the video,
no year, cover = thumbnail (also instead of your own). The imported video is the song's video again, and
sources found or added since are forgotten (`videos.reset_sources`, by `Source.origin`); imported sources lose their
wrong marks. Kept: a source that was the song's video and is in a YouTube playlist (else it would show as a new
song), and the one the file came from. Audio file (renamed, retagged), playlists and History stay. Undo brings all of it
back, the forgotten sources included.

### Delete Song (Actions box, song page)
`library.delete_song`: names, hints, history, sources, wrong marks, cover, playlist places go. A song a job works on is
deleted when the job ends (`app.job_delete`). No Undo; a new import makes a new song. The confirmation asks
(`ask_delete_song`, both ticked, only what the song has):
- **Keep the file:** stays as an untracked file, tags (incl. `LIBSYNC`) written first so a re-import is the same song.
  Unticked: Recycle Bin; a file that can't be deleted stays (jobs panel says why).
- **Keep the video in your YouTube playlist:** listed as untracked. Unticked (needs sign-in): removed from your
  playlists first (`app.job_delete`); if YouTube refuses, the song isn't deleted.

### Adding to / removing from a playlist (`app.change_playlist`)
From the row's playlist menu, Actions box, song page, playlist page. LibSync changes at once (YouTube ticked: in the job). For a playlist from
YouTube the confirmation has an unticked box (`ask_playlist`): **also remove from / add to the YouTube playlist** (every
video of the song in it / its video at the end), in a job that changes YouTube first and then LibSync (Video shows
*Working…*). Unticked → *Still in playlist* / *Not in playlist*; refused → nothing changes. Greyed out with the reason: not signed in, no video, video gone. No question
when the video is in the YouTube playlist anyway, or for a local playlist. Details: [youtube-account.md](youtube-account.md).
