# Song states

The **State** column shows five independent parts: Video, Database, Data, Cover, Audio File. An action on one part often
changes another: the actions are in [actions.md](actions.md) (Video actions: [sources.md](sources.md)). The row and
the song page share the markup (`templates/_pipeline.html`). Library filters built from these states: [ui.md](ui.md#library-filters).

## Video
One label, the first that fits: Local only, gone / blocked / members only, 18+, *Couldn't verify*, *Not in playlist*, *Still in playlist*, Video.
The menu still names every playlist mismatch. Green and dashed where the video doesn't matter: [below](#local-playlists).

| Label | `Source.video_state` | Meaning |
|---|---|---|
| Video | empty | Available. Dashed: a `replacement` stands in for a dead video; names stay those of the old one. |
| Couldn't verify (orange) | empty | YouTube never answered about it (`Source.last_checked` empty, `videos.unchecked`): the link in a file's tags, imported while YouTube couldn't be asked. *Unresolved state*. Any clear answer replaces it: *Check Video*, the daily account check, a playlist listing, a search that reads the video. |
| Not in playlist (orange) | empty | A YouTube playlist the song belongs to (not an invalid link) doesn't have its video (replaced only locally, removed on YouTube, or added to the playlist only in LibSync). From the last check (`untracked.mismatch`). |
| Still in playlist (orange) | empty | The song's video (or a former one) is in an imported YouTube playlist, but the song isn't in that playlist in LibSync. Also listed as untracked. |
| Video gone | `gone` | Deleted, private, channel terminated. The import snapshot keeps the song. |
| Blocked here | `blocked` | Not available in this country (also copyright blocks). |
| Members only | `members` | Channel members / Premium only. |
| 18+ | `age` | Needs an age-verified sign-in. Orange; green when downloaded, or when cookies and Deno are set (then it downloads). Not dead. |
| Local only (dashed, green) | `Track.local_only` | You said the audio file is enough: no video is needed, here or on YouTube, so no mismatch. A video left in a YouTube playlist is listed on the Import page ([sync.md](sync.md#the-list)). Without its file the song has the label it would have without the mark. |
| No Video | | No source linked (imported from a file without a link: [sync.md](sync.md#importing-files)). |
| Checking… | | A video check or source search is running. |
| Working… | | A job changes the song on YouTube first, then here, or deletes it ([youtube-account.md](youtube-account.md#order-youtube-first-then-libsync)). |

- Gone, blocked and members are dead (`Source.alive` false, `ytdlp.DEAD_STATES`): Audio File can't download.
  "Video gone (3)": sources found and waiting for your choice.
- The mismatch labels are *Unresolved state*, like possible duplicates. Replacing a video on YouTube only touches playlists the song is in, so a
  mismatch can remain.
- No action of another part changes the Video. Name resets go back to the song's own video (`library.names_source`:
  the preferred source, or the first non-replacement source), also when it is gone (its snapshot).

### Local playlists
A song with its audio file whose playlists are **all** local (`Playlist.only_here`: no link, or an
[invalid one](sync.md#what-a-check-does)) needs no video (`_light_view`: `quiet`, `app.QUIET`):
- Video gone, Blocked here, Members only, Couldn't verify and No Video keep their text, turn green and dashed, and are not
  *Unresolved state*. The filters by label still find them.
- Worked out each time: the old colour is back once one of its playlists has a working link, or its file is missing.
- Not for a song in no playlist, nor while a video of it is in a YouTube playlist it isn't in (*Still in playlist*).

## Database
| Label | Stored as | Meaning |
|---|---|---|
| Incomplete | `incomplete` not empty | A service didn't respond and the others gave no sure answer: [below](#incomplete). Goes before the others but DB approved. |
| Search DB | `db_status` empty, or `db_dirty` | Never searched, or something the search relied on changed. |
| Database | `matched` | An entry fits. |
| Unsure DB | `doubt` | An entry was found but something doesn't fit (length, version, the video names something else); the note says what. |
| Not in DB | `not_found` | Nothing found. (An entry marked wrong: Search DB.) |
| DB approved | `user_approved` | You are done searching: searches skip the song. Goes before all others; the last search's result stays underneath. Says nothing about the Data. |

- **Has an entry:** Database, Unsure DB, or Search DB with an old `db_id`.
- **Databases unreachable** (`unavailable`): no music database answered; or the song has an entry, no music database has
  a match and any service of the search didn't answer (also AcoustID, the anime databases,
  the description). A match counts whatever else failed. `app.run_check` puts back every Track column as it was before the check;
  a song without an entry keeps only `app.OFFLINE_COLUMNS` (its Database state says the check couldn't be done). A new
  column is covered without being listed. (Not a rollback: that would also undo what the caller did before.)
- **Wrong DB entries** (`db_rejected`): left out of every search of this song; listed on the song page.
- **Not in DB → Search DB** when a new search could find something (`matching.might_be_found_now`): you hint or lock title,
  artist, series or version; the song is downloaded (with an AcoustID key: the search can listen); another source becomes
  its video (not a replacement); wrong entries are forgotten; an AcoustID key is entered for the first time (downloaded
  songs). Songs with an entry or DB-approved are not touched; apart from your hints and locks they are not in the filter *Unsearched hints / locks*.
- The song page describes the found and each wrong entry ("Title · Artist · Album (2019) · 4:12", `Track.db_previews`,
  kept at each search). An older entry is read once when the page opens (`/tracks/{id}/entry-preview`, one counted call);
  nothing if offline. Anime song database entries have no preview.

## Incomplete
`matching._open_steps`, at the end of every search. `Track.incomplete` (`services/search_log.py`) keeps the open steps
and the services asked; `{}`: complete.

| Step (`http.step`) | Services | Open when |
|---|---|---|
| `video` (the video's title; only if YouTube never said anything about it: `videos.never_read`) | YouTube | it didn't respond, also with a match |
| `names` (*Which song is it?*: the anime in the video title) | AnisongDB, AnimeThemes, ANN, Jikan, AniList | never itself: a silent one counts for the entry |
| `entry` | AcoustID, Deezer, iTunes, MusicBrainz, the description (YouTube) | no match, and one didn't respond |
| `anime` (category Anime; not if series and Info are locked) | AnisongDB, AniList | one didn't respond, or `entry` is open (searched with a guess). Not when the opening / ending found from the video is the entry's song and AniList responded |
| `producer` (credited only to voices) | VocaDB | it didn't respond |
| `latin` (names in Latin letters) | MusicBrainz (artist), iTunes and Deezer (title) | the artist or title is still only in Japanese script (not locked or hinted), and a service for it didn't respond |
| `cover` | cover images | the entry's cover (or the thumbnail, for a song without a cover or whose entry is gone) couldn't be loaded because the service didn't respond. Not when there is none (404), you chose the cover, or the song has this very cover already |
| `details` (is the channel an artist) | | never: only listed |

- All responded and nothing found: Not in DB. A service is silent, another gives a match: Database. No entry and every
  service responded: the anime was looked up with unconfirmed names; that is not Incomplete, the Data note says it.
- In a job of several songs, a song that misses an answer is only saved as Incomplete if the answer isn't there when the job ends; it then
  follows ([collector.md](collector.md)).
- The entry, names and cover the song had stay (*Databases unreachable*, above).
- Ends with a complete search, or when you remove the entry, mark it wrong or reset the song. *Approve DB* only covers the
  label. An open `cover` also ends with a cover loaded by
  *Automatic Cover*, your own (also a kept one) or No Cover (`search_log.close`).
- Menu: "Incomplete search: AnisongDB did not respond" (several: "3 services"), *Show search logs* → the song page's
  section, there only while the song is incomplete. It lists the unverified fields with the reason
  (`search_log.unverified_fields`; not the ones you locked) and the services asked, step by step in the order asked.
- Only a search records this: a cover that couldn't be loaded at an import, a download or by *Automatic Cover* doesn't make
  a song Incomplete.
- Searching again within 10 minutes of a failure asks "Search anyway?" ([outages.md](outages.md#timers)).
- "Didn't respond" (`http.is_outage`): timeout, no connection, 5xx, 429, paused, budget used up; also an answer a music
  database lookup can't read. 404 / 400 are answers.

## Data
Green: every field is verified, or you approved the Data. `services/verified.py` (`unverified`: the open fields with the
reason, listed in the Data menu and on the song page).

| Label | When |
|---|---|
| Data (green) | Title, artist, series, Info and year are all verified. |
| Data (dashed) | Some aren't, but you approved them (`data_approved`). |
| Unsure Data (orange) | Some aren't. |

| Field | Verified when |
|---|---|
| any | You locked it. A hint: once a search confirmed or corrected it. |
| title, artist | A matched entry [fits the video](matching.md#fits-the-video) and the name is readable. Empty is not fine. |
| year | It comes from the matched entry. |
| series | Anime: AniList knows it, or the anime song database lists the song for it. Game: never (no game database is asked). Others: it is the matched entry's album. |
| Info | Anime: an anime song database lists the song; without OP / ED ("OST", "Season 2"), as the series: the databases list no soundtracks. Others: as the series. |
| series, Info, year empty | Every service responded. Not shown as verified for songs that aren't category Anime: nobody looked. |

- A service didn't respond: its fields are open, also empty ones (`search_log.reasons`).
- Kept at the end of every search: `Track.data_open` (title, artist, year: `matching.judge_data`; series, Info:
  `anime_info._judge`), with `data_status` / `data_note` for the judgement of the names (`data_conflicts`). `None`: searched
  before 2026-12-30; then only `data_status` counts, until the next search.
- A Data approval survives a search only if the judgement comes out exactly the same.

## Cover
| Label | `cover_source` | Meaning |
|---|---|---|
| Cover | `database` | Automatic: the matched entry's cover. Exists only while matched. |
| Thumbnail (dashed, green) | `youtube` (empty: from old versions) | Automatic: the video thumbnail (no matched entry). A match replaces it. |
| File Cover (orange) | `file` | The picture in the imported file. A match replaces it. *Unresolved state* until you keep it or an entry brings its cover. |
| My Cover (dashed, green) | `manual` | Uploaded by you, or kept (*Keep File Cover*, *Keep Thumbnail*). |
| Missing Cover (orange) | empty, no picture | None could be loaded. *Unresolved state*. The next search or *Automatic Cover* tries again. |
| No Cover (dashed, green) | `none` | Always your choice. |

My Cover and No Cover (`matching.OWN_COVERS`) are never replaced by anything automatic.

## Audio File
Audio File (downloaded) · Download (not yet) · No Audio File (playlist page) · Audio File struck through (can't: no video, video dead, or 18+ without cookies).

**Format** instead of Audio File: the file isn't of the library's [file type](files.md#file-types). Worked out on each render (`_light_view`: `other_type`); its menu has
what can be done ([actions.md](actions.md#audio-file)).

| Format | When |
|---|---|
| orange, *Unresolved state* | It can be converted, restored or downloaded again. |
| green, dashed (`stuck`) | Nothing can be done: an mp3 in an opus library, its video gone or none, no old file kept. The menu says why. The filter finds it too. |

## App start
No song is searched and no name, entry or cover of a checked song changes (`app.lifespan`). Only:
- interrupted jobs are marked failed (`jobs.mark_interrupted_jobs`); an interrupted renaming of every file starts again;
- alternative names are tidied (`aliases.tidy`): titles of gone songs forgotten, two groups of one name or one anime
  joined, every group with a row for its library name ([aliases.md](aliases.md));
- a format cleanup job for artist/title not in the clean format yet (comma list, "feat." to artists; spelling only,
  never Search DB; not for names an undone clean-up put back: `app.artist_cleanup_needed`);
- `auto_check`: library folder and playlists compared ([sync.md](sync.md)): a known video can become gone (or back),
  a wrong link in a file is corrected; nothing imported;
- sound comparison for [possible duplicates](duplicates.md).

Later, once a day: the [daily clean-up](data-locations.md#the-daily-clean-up).

Before that, the server makes the daily backup and checks the in-use marker ([data-locations.md](data-locations.md)).

## When green turns orange
Only through something you do, or something going offline.

| Part | Turns orange when |
|---|---|
| Video | A playlist import or check, the daily account check, a download or *Check Video* finds it gone, blocked, members only or 18+. |
| Database | You edit title, artist, series or version; a search you start comes out differently; you remove / mark wrong / forget entries or reset the song. |
| Data | A search judges differently; you hint a field; you remove the Data approval or the entry. |
| Cover | An automatic cover has no thumbnail to fall back on, or the song gets another video whose thumbnail can't be loaded (Missing Cover). |
| Audio File | The audio file is no longer where the app put it. You choose the other file type in Settings. |

Health checks: Video: the playlist listing (deleted/private/members), signed in a daily check of every video through
the YouTube account (also 18+), *Check Video*, a failed download ([sources.md](sources.md#how-a-video-is-checked)). Audio File: on every row render. Database entry: never; a deleted entry shows only when an action reads
it again ("no longer has the entry", nothing changes).

## What always holds
- The official cover only exists with a matched entry; names an entry gave never outlive it.
- A thumbnail never outlives its video as the song's Video.
- Removing an entry by any way (remove, mark wrong, reset) drops the Data approval; only locked fields are verified until the next search or your approval.
- Hints are overwritten only by a match, reset, *Automatic Data*, *Reset Song*; locks only by reset and *Reset Song*.
- Wrong DB entries are forgotten only by *Forget wrong DB Entries*, *Reset Song*, and adding that entry yourself.
- Nothing changes at app start or while a database is unreachable.
