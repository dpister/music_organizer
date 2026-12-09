# Song states

The **State** column of the library shows five independent parts for every song: Video, Database, Data, Cover
and File. They are not steps in a fixed order: an action on one part often changes another. This file lists the
states of each part, every action, and everything an action changes *implicitly*.

How a search decides is in [matching-rules.md](matching-rules.md); what names should look like is in
[naming-rules.md](naming-rules.md). The code is `app.py` (`run_check`, `reject_entry`, `drop_entry`, `approve_song`,
`fill_data`, `reset_song`, `row_action`, `bulk_edit`) and `services/matching.py` (`check_track`, `approve`, `unapprove`,
`mark_not_found`, `remove_entry`, `forget_wrong_entries`, `judge_data`, `redetect_cover`).

Every action has one name and one emoji (`ACTION_LABELS` in `app.py`), used in the state menu of a row, in the
Actions box and on the song page. The Actions box has one line per part, with the buttons in the order of the
row's menu. A row's menu only shows the actions that apply to that song; the Actions box always shows all of
them and skips the selected songs an action doesn't apply to.

The song page has the same five parts with the same menus in its **State** box, in one line
(`templates/_pipeline.html`, shared with the row). An action there does exactly what it does in the row; the page
is loaded again afterwards, and keeps reloading while a check or download of the song is running.

The song page also says what the found entry and each wrong entry is, in words ("Title · Artist · Album (2019) ·
4:12", `Track.db_previews`). The words are kept at each search. An entry from before that is read from its
database once, when the page opens (`/tracks/{id}/entry-preview`, one counted call per entry); nothing is shown if
the database can't be asked. Entries of the anime song databases have no preview.

## The parts and their states

### Video
| Label | Meaning |
|---|---|
| Video | The YouTube video is available. |
| Video gone | The video was deleted or made private. The snapshot taken at import keeps the song. |
| No video | No upload is linked. |

No action of the other parts changes the Video. It is what every name reset goes back to.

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
- another upload becomes the song's video (other names to search with);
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
| File (struck through) | Can't be downloaded: the video is gone. |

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
- cover = the video's thumbnail, **also instead of your own cover**.

The downloaded file and the playlists stay. The file is renamed and retagged.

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
No song is searched, and no name, entry, cover or state of a checked song changes. The app only:
- marks jobs that were interrupted by the last shutdown as failed;
- tidies the alternative names (the Names page): clean series names, artist names that are a credit of
  several artists are forgotten, and two groups for one name are joined under the name your songs use
  ([naming-rules.md](naming-rules.md#one-group-per-name)). Title groups are named after the title their song
  shows. A series group is tied to the anime (AniList id) its songs are filed under, and two groups of one anime
  are joined ([series and seasons](naming-rules.md#series-and-seasons)). No song changes;
- judges the Data of songs that have a search result but were never judged (libraries from before the Data state);
- queues a format cleanup for songs whose artist or title isn't in the clean format yet (comma list, "feat." moved
  to the artists). It changes the spelling only; it never makes a song "Check DB".

## When a green part can turn orange
Only through something you do, or through something going offline:

| Part | Turns orange when |
|---|---|
| Video | An import of a playlist that contains the video, or a download, finds the video deleted or private. |
| Database | You edit title, artist, series or variant (Check DB). A search you start comes out differently (Search, Recheck changed songs, Add own DB Entry, an Unsure entry in Fill in Data automatically). You remove the entry, mark it as wrong, forget the wrong entries, or reset the song. |
| Data | A search you start judges the names differently. You remove the Data approval, or the entry. |
| Cover | You choose No cover, or an automatic cover has no thumbnail to fall back on. |
| File | The file is no longer where the app put it (moved or deleted outside the app). |

### Health checks
- **Video:** not checked on a schedule. Its state is updated when a playlist containing it is imported again, and
  when a download fails because the video is gone.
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
