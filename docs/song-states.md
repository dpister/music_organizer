# Song states

The **State** column of the library shows five independent parts for every song: Video, Database, Data, Cover
and File. They are not steps in a fixed order: an action on one part often changes another. This file lists the
states of each part, every action, and everything an action changes *implicitly*.

How a search decides is in [matching-rules.md](matching-rules.md); what names should look like is in
[naming-rules.md](naming-rules.md). The code is `app.py` (`run_check`, `reject_entry`, `drop_entry`, `approve_song`,
`fill_data`, `reset_song`, `row_action`, `bulk_edit`) and `services/matching.py` (`check_track`, `approve`, `unapprove`,
`mark_not_found`, `remove_entry`, `forget_wrong_entries`, `judge_data`, `redetect_cover`).

Every action has one name and one icon (`ACTIONS` in `app.py`), used in the state menu of a row, in the
Actions box and on the song page. The Actions box has one line per part, with the buttons in the order of the
row's menu. A row's menu only shows the actions that apply to that song; the Actions box always shows all of
them and skips the selected songs an action doesn't apply to.

The song page has the same five parts with the same menus in its **State** box, in one line
(`templates/_pipeline.html`, shared with the row). An action there does exactly what it does in the row; the page
is loaded again afterwards, and keeps reloading while a check or download of the song is running.

**While an action works.** A single song's action runs at once; until its answer comes, the song's states fade and
the clicked action reads "· working…" (a button that loads the page again: the whole page fades). Some take a
while: putting names back to what the video says can ask the anime databases (Remove / Mark wrong DB Entry,
Approve without DB Entry when there is an entry, Reset Song), covers are downloaded, an added upload is read from
YouTube. **Several songs at once** (the Actions box): what can take long runs in the jobs panel
(`app.job_bulk_entries` for Remove / Mark wrong DB Entry and Approve without DB Entry, `job_delete` for Delete
Song, `job_sync_files` for renaming and tagging the files after a field, the cover, a playlist or a name on the
Names page changed); the change itself is saved at once where it needs nothing online.

The song page also says what the found entry and each wrong entry is, in words ("Title · Artist · Album (2019) ·
4:12", `Track.db_previews`). The words are kept at each search. An entry from before that is read from its
database once, when the page opens (`/tracks/{id}/entry-preview`, one counted call per entry); nothing is shown if
the database can't be asked. Entries of the anime song databases have no preview.

These ask first (a confirmation window, texts: `CONFIRMS` in `app.py` and the templates): Delete Song, Reset Song,
taking a song out of a playlist, adding one to a playlist that comes from YouTube, No cover, and Automatic Cover / Use YouTube thumbnail if you uploaded the cover.
Database actions, 🗑 of a field, Wrong song and Forget don't: they can be taken back. The window can have tick boxes
(`confirm_option`): what to keep ([Delete Song](#-delete-song-actions-box-song-page)), and whether YouTube changes too
([playlists](#adding-to-and-removing-from-a-playlist)).

## The parts and their states

### Video
Only one label shows, the first that fits: gone / blocked / members only, 18+, *Not in playlist*, *Still in playlist*,
Video. The menu names every playlist mismatch, also when the label is another one. Replacing the video on YouTube only
changes playlists that the song is in, in LibSync and on YouTube, so a mismatch stays and shows afterwards.

| Label | `Source.video_state` | Meaning |
|---|---|---|
| Video | empty | The YouTube video is available. |
| Video (dashed) | empty, `replacement` | Another upload of the same song stands in for a video that is gone. The names stay those of the old video. |
| Not in playlist (dashed) | empty | The video is there, but a YouTube playlist the song belongs to doesn't have it: you replaced the song only locally, took the video out on YouTube, or put the song into that playlist in LibSync. Not a problem to fix: green, not in *Needs fixing*. Decided from the last check (`untracked.mismatch`); gone, blocked and 18+ come first. |
| Still in playlist (dashed) | empty | The other way round: the song's video, or one it had before, is in a YouTube playlist you imported, but the song isn't in that playlist in LibSync (you removed it only in LibSync). Green too; the video is also listed under Untracked songs. *Not in playlist* comes first. |
| Video gone | `gone` | Deleted, private, or the channel was terminated. The snapshot taken at import keeps the song. |
| Blocked here | `blocked` | Not available in this country (also: blocked on copyright grounds here). |
| Members only | `members` | Only for the channel's members or YouTube Premium. |
| 18+ | `age` | Age-restricted: the video is there, but YouTube only plays it to a signed-in, age-verified account. Orange: it can't be downloaded yet; green: the YouTube cookies and Deno are set (Settings), so it downloads. Not dead: not in the Video gone tab. |
| No video | | No upload is linked (a song imported from a file without a link: [sync.md](sync.md)). |
| Checking… | | A video check or a search for another upload of the song is running. |

Video gone, Blocked here and Members only are "dead" (`Source.alive` false): the song is in the **Video gone** tab
and its File can't be downloaded. A number after the label, "Video gone (3)", counts the uploads found for it that
wait for your choice.

What YouTube's answer means is decided in one place (`sources/ytdlp.classify_error`, used by the import, the video
check, a download and Add another Upload). An answer that says nothing about the video ("try again later", "confirm
you're not a bot", a network error, no formats) changes nothing: a video is never marked dead because YouTube was
busy.

No action of the other parts changes the Video. The song's own video (`library.names_source`: the preferred
upload, or, when that is a replacement, the first upload of the song that isn't) is what every name reset goes
back to, also when it is gone: its snapshot keeps its title, channel and length.

### Database
| Label | Stored as | Meaning |
|---|---|---|
| Check DB | `db_status` empty, `unavailable`, or `db_dirty` | Never searched, the databases were unreachable, or something the last search relied on changed since (a name, the wrong-entry marks). |
| Database | `matched` | A database entry fits the song. |
| Unsure | `doubt` | An entry was found, but something doesn't fit (length, version, or the video names something else). The note says what. |
| Not in DB | `not_found` | No entry was found, or you marked the one found as wrong. |
| DB approved | `user_approved` | You said no entry is needed. The song has no entry, and searches leave it alone. |

**Not in DB goes back to Check DB** when something changes that a new search could use (`might_be_found_now`):
- you edit title, artist, series or variant;
- the song is downloaded (with an AcoustID key set: the search can now listen to the file);
- another upload becomes the song's video (other names to search with; not a replacement for a dead video,
  whose names stay those of the old video);
- you forget the wrong DB entries;
- an AcoustID key is entered in Settings for the first time (downloaded songs).

Songs with an entry and DB-approved songs are not touched by these. Except for your edits, such songs are not
part of *Recheck changed songs*: select them (tab "Not in database") and search.

A song **has an entry** when it is Database or Unsure, or when it is Check DB with an entry from before (`db_id`).

**Wrong DB entries** (`db_rejected`) are a list kept next to the state: entries you marked as wrong are left out
of every search of this song. They are listed on the song page.

### Data
How far title, artist, series and Info can be trusted. Judged at the end of every search (`judge_data`).

| Label | Stored as | Meaning |
|---|---|---|
| Data (green) | `confident` | A matched entry fits the video and every name is readable. |
| Data (dashed) | `data_approved`, or DB approved | You approved the names. |
| Data? | `conflict`, `unverified` or empty | The video says something else, a name is only in Japanese script, the names are a best guess from an Unsure entry, no database confirmed them, or they were not judged yet. |

Each name field is automatic, a hint (💡) or locked (🔒); see
[matching-rules.md](matching-rules.md#who-decides-a-field).

### Cover
| Label | Stored as | Meaning |
|---|---|---|
| Cover | `database` | Automatic: the official cover of the matched entry. Only exists while the entry is matched. |
| Thumbnail | `youtube` | Automatic: the video's thumbnail, because no entry is matched. |
| My thumbnail | `thumbnail` | The video's thumbnail, chosen by you. |
| My cover | `manual` | Uploaded by you. |
| No cover | `none` or nothing | You chose none, or none could be loaded. |

An automatic cover follows the database entry. A cover you chose (My thumbnail, My cover, No cover) is never
replaced by anything automatic.

### File
| Label | Meaning |
|---|---|
| File | Downloaded. |
| Download | Not downloaded yet. |
| File (struck through) | Can't be downloaded: the video is gone, or it is 18+ and no YouTube cookies are set. |

## Video actions

The Video menu of a row offers what applies: *Open video* (a working one), *Find another Upload* (a video that is
gone or 18+, or no video), called *Show alternative uploads (2)* once the song has other uploads to show, *Search on YouTube* (YouTube's search for
the song's names, in your browser), *Replace song on Youtube* (the song's video isn't in the YouTube playlist, but an
older one of it is), *Add video link* (asks for the link in the app's own
window), *Check Video* and *Show known sources* (the song page's Sources). The Actions box has *Check Video* and
*Find another Upload* for the selected songs.

The song page lists the song's uploads under **Sources** (the star: the one in use), the uploads found for it under
**Suggestions** (only while there are any, best first: *Replace song locally*, *Wrong song*) and the ones marked as not
this song under **Wrong sources**.

### Check Video
Asks YouTube about each upload of the song (one call each, `services/videos.check_video`) and stores its state.
- **Gone, never seen alive** (a video that was dead before the import has no snapshot and is named
  "Unavailable video (id)"): its title, channel, length and description come from the newest copy of its page that
  the Internet Archive's Wayback Machine saved while it was online (`metadata/archive.py`); the reason says so, with
  the date of the copy. The song then gets its names from that title (as on import) and is searched in the databases.
  Nothing found: the song stays "Unavailable video" for you to name.
- A video found gone, blocked or members only: Video gone (or its label), the song is marked for review.
- A video that is there again: Video.
- **Implicitly:** nothing else. The names don't change (except for an "Unavailable video" song, above).
- A playlist import runs it at once for the new songs whose video is already gone.

### Find another Upload / Show alternative uploads (one song: the upload window)
Opens a window with **one upload at a time** (`videos.alternatives`): first the uploads the song already has (used
before an Undo, imported, your links), then the ones a search found, best first. Never a wrong source or one that is
gone. It shows its thumbnail (opens it on YouTube), an audio player,
its channel and length, and how alike it sounds to the song's file ("Sounds the same as your file (93 %)"). The
audio is the upload's own, played by LibSync (YouTube's embedded player refuses many uploads): it is
kept for a day (`videos.fetch_preview`, `%LOCALAPPDATA%\LibSync\staging\previews`); a turning circle shows until it
can play, and a server that doesn't answer is given up after about 20 s and another one
is asked (`ytdlp.download`). It is the whole file in the best
quality YouTube serves (yt-dlp's "bestaudio/best", not converted).
- A song that has a file: **Your file** has its own player below **This upload**. One starts, the other pauses.
- **Keep my file / Overwrite it with the upload's audio** (only with a file, kept unless you choose) applies to both Replace
  buttons and to a link of your own.
- No uploads to show yet: YouTube is searched first (`services/videos.find_uploads`; the rules:
  [matching-rules.md](matching-rules.md#replacing-a-dead-video)); the window waits and can be closed meanwhile.
  Here nothing is used on its own, not even the same sound: you see it first.
- **In the background** (`app.job_compare_uploads`): the audio of the first upload is fetched as soon as the search is
  done, whether the window is open or not. If the song has a file, the first is then compared with it, then the others;
  the percentage appears by itself. Without a file the others are fetched when they are shown.
- **Replace song on Youtube:** this upload takes the place of the old video in the YouTube playlists of the song that
  still have it, and the old one is taken out (`untracked.replace_on_youtube`, with your YouTube account:
  [sync.md](sync.md#replacing-a-video)); then as *Replace song locally*. If YouTube refuses, nothing changes and the
  window says why. Greyed out, with the reason, when you aren't signed in or no YouTube playlist has the old video.
- **Replace song locally:** it becomes the song's video in LibSync only (below), the window closes and the page
  reloads. The song is *Not in playlist*, and the old video is an untracked song while it is in the YouTube playlist.
- **Show next / Previous upload:** only looking, in a fixed order (the song's own uploads, then the found ones).
- **Find something else** (on the last upload): none of them is the song. All the uploads you saw go to **Wrong
  sources** and are never suggested again, and YouTube is searched again. *Previous upload* on the first one (or when
  nothing is left) takes these marks back, the last one first (`Source.rejected_at`).
- Nothing (more) found: YouTube's search in your browser and a field for a link, with the same two
  Replace buttons.

### Find another Upload (Actions box, selected songs)
The same as the button of one song, for each selected song: YouTube is searched (not for a song that already has other
uploads to show), then the first upload of each is fetched and the uploads are compared with the song's file.
**Nothing is replaced:** the uploads wait in the song's Video menu, *Show alternative uploads (3)*, where you choose.

### Replace song locally / Add video link / Use this (Sources)
The upload (a link you paste, one from the upload window, or one of the song's own uploads again) becomes the
song's video (`videos.use_upload`).
- The video it takes over from is gone or 18+: it is a **replacement** (names stay). The song's first upload is never
  a replacement: choosing it again is going back. Otherwise it is the song's new video: other names to search with
  (Not in DB goes back to Check DB).
- The other uploads found are discarded (a new search may find them again); wrong sources are kept.
- It is in the **History** (field "video", from → to); **Undo** makes the upload before it the song's video again.
  Undo never changes YouTube: after *Replace song on Youtube* the new video stays in the playlist (untracked then).
- **Then, as for a newly imported song** (`refresh_after_pick`, also after a sound match and after Undo): the
  databases are searched (the names start from the song's own video) and the automatic cover follows: the entry's
  cover, else the new video's thumbnail. A cover you chose stays.
- **The file:** a song without one gets it at once from the audio the upload window kept, converted to the
  library's format: no second download (`download.usable_preview`; for m4a / opus only when the kept audio is that
  stream, otherwise *Download* fetches it). A song that has a file keeps it, unless you chose *Overwrite* in the upload
  window: then the new file is made first, and the old one goes to the Recycle Bin. If that fails, the old file stays
  and the jobs panel says why.
- **Where the file came from** (`AudioFile.source_id`) is remembered: *Your file* marks that upload under Sources. The
  upload in use shows no sound percentage: you chose it.
- An upload that belongs to another song is refused; one that can't be played says why.

### Wrong song / Find something else / Forget (Wrong sources)
The upload is not this song (`Source.rejected`): it moves to **Wrong sources** and is never suggested or used
again. If it was the song's video, the song has none until you choose one. **Forget** takes the mark back: the
upload is back where it was (one of the song's own uploads under Sources, a found one under Suggestions).
*Forget wrong sources* does it for all of them.

## Database actions

### 🔎 Search Databases
A song that is **DB approved** is skipped: nothing happens. For every other song:
1. **Names:** every automatic name field goes back to what the video says; hints and locked fields stay.
2. **Database:** the search runs ([order](matching-rules.md#order-of-a-database-check-job_check_db--check_track)).
   Entries marked as wrong are left out. The result is Database, Unsure or Not in DB.
3. **Data:**
   - Database: the entry's names replace the automatic fields and correct hints. Data is judged: green or Data?.
   - Unsure, the names fit the video: the entry's names are filled in as a best guess. Data? until you decide.
   - Unsure, the video contradicts it: the names stay the video's. Data?.
   - Not in DB: the names stay the video's (anime info is still filled in). Data?.
   - A Data approval is kept only if the judgement is exactly the same as before.
4. **Cover:** an automatic cover follows the result: the entry's cover for Database, the thumbnail otherwise. A
   cover you chose stays.
5. **File:** renamed and retagged to the new names; the cover in the file is replaced.
6. **Databases unreachable:** nothing changes: names, entry, state and cover stay as they were.

**↻ Recheck changed songs** runs exactly this search for every song you edited by hand since its last search: a
💡 hint or 🔒 lock on title, artist, series, Info or variant. It needs no selection. Songs that were never
searched, or whose entry you removed, are not included (select them and search): otherwise the button would bring
a removed entry straight back.

### ✓ Use found DB Entry (Unsure songs)
The entry is read again by its id (not searched), and counts as a match: effects as for *Database* above. Its
names replace the automatic fields even where the video says something else. Data is approved (you chose the
entry). Nothing else is searched.

### ➕ Add own DB Entry
You give the link of one song: a Deezer track, a MusicBrainz recording or an Apple Music song. Only that entry is
judged; nothing else is searched, and the entry is **never discarded**.
- It goes through the same checks as a found entry: title, artist, version, length,
  [fits the video](matching-rules.md#fits-the-video).
- A downloaded song is also listened to (audio fingerprint): if AcoustID is sure the file is a recording by
  other artists, or another song of the same artists, the entry is doubted. A MusicBrainz entry is compared by
  its id. A Deezer or Apple entry has no id in common with the fingerprint's recordings (they are MusicBrainz
  recordings), so it is compared by artist and title, with the rules a fingerprint is compared to a video with:
  alternative names count, and for titles in different scripts the artist decides.
- Everything passes: Database, with all the effects of a match.
- Something doesn't: **Unsure**, with the reason in the note. The names stay the video's unless only the length
  or version is in doubt (best guess). *Use found DB Entry* then takes it anyway.
- A DB approval ends. If the entry was marked as wrong, the mark is removed.
- A link that can't be read changes nothing (the job says so).

### ✓ Approve without DB Entry
"This song needs no database entry."
- **Database:** DB approved. An entry the song has is removed first, exactly like *Remove DB Entry* (it is
  **not** marked as wrong).
- **Names:** with an entry removed, automatic fields go back to what the video says; hints and locks stay.
  Without an entry nothing changes.
- **Data:** counts as approved.
- **Cover:** an automatic cover goes back to the thumbnail.
- **Later searches** (Search Databases, Recheck changed songs) skip the song while the approval stands. Only
  *Add own DB Entry* ends it.

### ✕ Remove DB approval
The song can be searched again; its state is Check DB or Not in DB. Names and cover don't change. Data is orange
again unless it was approved separately.

### ➖ Remove DB Entry (songs with an entry)
- **Database:** Check DB (never searched). The entry is **not** marked as wrong: the next search may find it again.
- **Names:** automatic fields back to what the video says; hints and locks stay. A year the entry gave is removed.
- **Data:** Data? (not judged); a Data approval and a DB approval are dropped.
- **Cover:** an automatic cover goes back to the thumbnail; a cover you chose stays.

### ✕ Mark wrong DB Entry (songs with an entry)
The same as *Remove DB Entry*, plus: the entry is added to the wrong DB entries and the state is Not in DB.

### ↶ Forget wrong DB Entries
The list is emptied. Nothing else changes, but the last search left those entries out, so the state becomes
Check DB. On the song page, each entry of the list also has its own "↶ Forget" (only that one is taken off the
list; the effect is the same).

## Data actions

The names work like the cover: either the app fills them in, or you do (type into a field with 💡 or 🔒, then
approve).

### ↺ Fill in Data automatically
The names as the app itself writes them:
- **The song has a database entry:** the entry is read again by its id and its names are filled in, as after a
  search that found it. Nothing is searched. A matched entry stays matched; an Unsure entry is judged again
  (best guess if its names fit the video, else the video's names).
- **No entry:** what an import of the video gives today.
- **Hints (💡) are overwritten; locked fields (🔒) stay.** The overwritten fields are automatic afterwards, not
  hints: the value didn't come from your hint. (Only a search that corrects a hint keeps it a hint.)
- A "Check DB" that was only there because of your hint goes back to "Not in DB". One with another reason (a
  download, forgotten wrong entries) stays.
- **Data** is judged again with an entry; without one, a Data approval is dropped if a name changed.
- **Database, Cover:** unchanged, unless the Unsure judgement comes out differently.
- If the entry can't be read (offline, or the database no longer has it), nothing changes; the job says so.

### ✓ Approve Data (songs with an orange Data?)
Data counts as fine. Nothing else changes. The approval is dropped when a later search judges the names
differently, and by every action that removes the entry.

### ✕ Remove Data approval
Data is orange again. Nothing else changes.

## Other actions

### ♻ Reset Song
As if the song had just been imported and never searched:
- no database entry (Check DB), no wrong DB entries;
- no hints, locks or approvals, and the track is unfrozen;
- names from the video, no year;
- cover = the video's thumbnail, **also instead of your own cover**;
- the imported video is the song's video again (in the History), and every upload found or added since is
  forgotten: suggestions, wrong sources, a replacement or a link you added (`videos.reset_uploads`;
  `Source.origin`). The imported uploads lose their "wrong" marks. Two exceptions stay known as the song's: an upload
  that was the song's video and is in one of your YouTube playlists (forgotten, it would be listed as a new song), and the
  one the song's file came from.

The downloaded file, the playlists and the History stay. The file is renamed and retagged.

### Merge into this song (Possible duplicates, song page)
Makes one song of two (`duplicates.merge`). The song whose page you are on stays, with its names, cover, video and file.
- The other song's uploads are listed under its Sources ("from a merged song"). They are known then: never imported again
  as new songs. Wrong marks stay; found suggestions are dropped. The names never come from a merged upload.
- It joins the other song's playlists, at that song's place.
- It takes the other song's video or file only if it has none, or the file if you tick *Use the other song's file*. The
  file that isn't used goes to the Recycle Bin.
- *Also remove the other video from the YouTube playlist that has both* (unticked; needs the sign-in): otherwise the
  video is listed on the Import page as "this song has another video now".
- The other song's names, hints, history and cover are lost. It is in the History (field "merged") without Undo.
- Refused while a job works on one of the two songs.

### 🗑 Delete Song (Actions box, song page)
The song leaves the database (`library.delete_song`): its names, hints, history, uploads, wrong marks and cover, and its
place in the playlists. A song a job still works on is deleted when that job is done. There is no Undo; importing it
again makes a new song. The confirmation window asks what to keep, both ticked (only what the song has):
- **Keep the file:** it stays in the library folder and is listed as an untracked file. Its tags are brought up to date
  first: imported again, it is the same song ([sync.md](sync.md#what-is-written-into-a-file)). Unticked: it goes to the
  Recycle Bin. A file that can't be deleted stays, and the jobs panel says why.
- **Keep the video in your YouTube playlist:** it is listed as an untracked video ([sync.md](sync.md)). Unticked: the
  song's videos are removed from your YouTube playlists in the background (`app.job_change_youtube`). Needs the YouTube
  sign-in, else it can't be unticked.

### Adding to and removing from a playlist
In the library (a song's playlist menu, the Actions box), on the song page and on the playlist's page
(`app.change_playlist`). LibSync changes at once. For a playlist that comes from YouTube the confirmation window has a
tick box, not ticked:
- **Also remove it from the YouTube playlist:** every video of the song that is in it. **Also add it to the YouTube
  playlist:** the song's video, at the end. In the background; the Video shows "Checking…" meanwhile.
- Not ticked, or YouTube refused (the jobs panel says why): the Video says *Still in playlist* or *Not in playlist*.
- Greyed out, with the reason: not signed in, no YouTube video, video gone. No question when adding a song whose video
  is in the YouTube playlist anyway, or for a playlist that is only in LibSync.

### Editing a name (💡 / 🔒 / 🗑)
- Title, artist, series or variant changed: the Database state becomes Check DB (the entry stays attached until
  the next search).
- A hint or lock is yours: the Data judgement doesn't count it as a conflict.
- The song is included in *Recheck changed songs*.

### Cover actions
- **↺ Automatic Cover:** the cover follows the database entry again: the official cover while an entry is
  matched, else the video's thumbnail. Nothing is searched.
- **▶ Use YouTube thumbnail:** My thumbnail. Your choice: a match doesn't replace it.
- **⬆ Upload my own Cover:** My cover. In the Actions box, one image goes to every selected song.
- **✕ No cover:** no cover.

Only the cover (and the cover inside the file) changes.

### ⬇ Download
The File changes. A song that is Not in DB goes back to Check DB (if an AcoustID key is set): the next search
also listens to the file (audio fingerprint). Nothing is searched by the download itself, and songs with an entry
keep their state.

### ✕ Stop (a job in the jobs panel) / ⏻ Quit / ⟳ Restart
A running job stops after the song it is on: that song is not saved, so it stays exactly as it was before the
job; the songs before it keep their result. A queued job never starts. Songs that weren't reached show their old
state (no longer "Checking…"); search them again when you like. Quit and Restart stop the running job the same way.

A finished job leaves the panel after 2 minutes; one that failed or was stopped after 10 minutes, so you see what
went wrong. ✕ next to a finished job removes it at once, *Clear* removes all finished ones.

## What is filled in automatically

A field is filled in automatically only while it is **automatic**: not locked (🔒), not a hint (💡), and the track
is not frozen. A hint is searched with and may be corrected by a match; a locked field is never touched.

### When
| When | What is filled in | From |
|---|---|---|
| **Import** | title, artist, series, Info, category, variant | The video title and channel (the parser). For anime songs, the anime databases add the official series name, "OP1 / ED2 / Season 2", and the song's title and artist when the video only says "Anime X Opening 1". |
| | category | A real signal in the video (OP/ED, an anime database hit); otherwise the playlist's default category. |
| | cover | The video's thumbnail. |
| | Database, Data | New songs are searched right after the import (if database checks are on in Settings). |
| **Start of every search** | title, artist, series, Info, category, variant | Put back to what an import of the video gives today. |
| **Search: match** | artist | The entry's artist list, in Latin letters where known; voices and a confirmed channel artist are added ([naming rules](naming-rules.md#artist)). |
| | title | The entry's title, cleaned. A Latin title is not replaced by a Japanese-script one. |
| | year | The entry's year, only if the year is empty. |
| | series, Info | Anime songs: the anime, OP/ED number and season ([anime info](matching-rules.md#anime-info-enrich_anime-songs-in-the-anime-category)). |
| | cover | The entry's cover. |
| **Search: Unsure, names fit the video** | artist, title, year, series, Info | As for a match (the best guess). Not the cover. |
| **Search: Unsure, video contradicts** | series, Info | Anime info only. Title and artist stay the video's. |
| **Search: not found** | series, Info; rarely title and artist | Anime info only. Title and artist only when the anime database has them the other way round. |
| **Use found DB Entry / Add own DB Entry** | as for a match | That one entry. |
| **Fill in Data automatically** | title, artist, series, Info, category, variant (hints too); year if empty | The song's entry if it has one, else the video as on import. |
| **Changing a playlist's default category** | category | Songs of the playlist whose category is only a guess. |
| **Every change of a field or cover** | file name, folder, tags, cover in the file | The fields ([naming rules](naming-rules.md)). |
| **App start** | nothing | See [What happens at app start](#what-happens-at-app-start). |

### When not
- **Locked fields (🔒):** never.
- **Hints (💡):** not reset at the start of a search; changed only when a match corrects them, or by *Fill in Data
  automatically*.
- **Frozen track:** no field.
- **DB approved:** searches skip the song, so nothing is filled in.
- **Variant:** only ever from the video (or you). No database changes it.
- **Category:** only from the video or the playlist default. No database search changes it.
- **Year:** never overwritten once it has a value; removed only together with its entry (*Remove DB Entry*,
  *Mark wrong DB Entry*, *Reset Song*). A search that no longer matches leaves it.
- **Series and Info:** only for songs in the Anime category, and the series only in the spelling AniList confirms.
- **My thumbnail / My cover / No cover:** never replaced, except by *Automatic Cover* and *Reset Song*.
- **Databases unreachable:** nothing changes.
- **Database checks or anime lookups turned off in Settings:** nothing is searched; names come from the parser alone.
- **Data approval, DB approval, wrong DB entries:** never set automatically, only dropped
  ([what always holds](#what-always-holds)).

## What happens at app start
No song is searched, and no name, entry or cover of a checked song changes. The app only:
- marks jobs that were interrupted by the last shutdown as failed;
- tidies the alternative names (the Names page): clean series names, artist names that are a credit of
  several artists are forgotten, and two groups for one name are joined under the name your songs use
  ([naming-rules.md](naming-rules.md#one-group-per-name)). Title names go to their own song (older
  versions shared them between songs of one name), and title groups are named after the title their song shows. A series group is tied to the anime (AniList id) its songs are filed under, and two groups of one anime
  are joined ([series and seasons](naming-rules.md#series-and-seasons)). No song changes;
- judges the Data of songs that have a search result but were never judged (libraries from before the Data state);
- queues a format cleanup for songs whose artist or title isn't in the clean format yet (comma list, "feat." moved
  to the artists). It changes the spelling only; it never makes a song "Check DB".
- compares the library folder and your YouTube playlists with the library ([sync.md](sync.md)): a known video can
  become "Video gone" (or be back), and a wrong video link in a song's file is corrected. Nothing is imported;
- compares the sound of the files, for the hint [possible duplicates](matching-rules.md#possible-duplicates).

## When a green part can turn orange
Only through something you do, or through something going offline:

| Part | Turns orange when |
|---|---|
| Video | An import of a playlist that contains the video, a download or *Check Video* finds the video gone, blocked, members only or 18+. |
| Database | You edit title, artist, series or variant (Check DB). A search you start comes out differently (Search, Recheck changed songs, Add own DB Entry, an Unsure entry in Fill in Data automatically). You remove the entry, mark it as wrong, forget the wrong entries, or reset the song. |
| Data | A search you start judges the names differently. You remove the Data approval, or the entry. |
| Cover | You choose No cover, or an automatic cover has no thumbnail to fall back on. |
| File | The file is no longer where the app put it (moved or deleted outside the app). |

### Health checks
- **Video:** not checked on a schedule. Its state is updated by *Check Video*, when a playlist containing it is
  imported again (a listing shows deleted, private and members-only videos, never blocks or age limits), and when a
  download fails because of the video.
- **File:** checked every time a row is shown (does the file exist on disk).
- **Database entry:** never checked. An entry that a database deleted later stays "Database"; it only shows when
  an action reads the entry again (*Use found DB Entry*, *Fill in Data automatically*: "no longer has the entry",
  nothing changes).
- **Databases unreachable** during a search: nothing changes.

## What always holds
- DB approved and a database entry never exist together.
- The official cover only exists with a matched entry.
- Names an entry gave never outlive the entry.
- Removing an entry by any way (remove, mark wrong, approve without entry, reset) drops the Data approval.
- Hints are only overwritten by a match, 🗑, *Fill in Data automatically* and *Reset Song*; locks only by 🗑 and
  *Reset Song*.
- Wrong DB entries are only forgotten by *Forget wrong DB Entries*, *Reset Song*, and by adding that entry yourself.
- Nothing changes at app start, and nothing changes while a database is unreachable.
