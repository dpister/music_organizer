# Song states

The **State** column shows five independent parts: Video, Database, Data, Cover, Audio File. An action on one part often
changes another: the actions are in [actions.md](actions.md) (Video actions: [sources.md](sources.md)). The row and
the song page share the markup (`templates/_pipeline.html`). Library filters built from these states: [ui.md](ui.md#library-filters).

## Video
One label, the first that fits: Local only, gone / blocked / members only, 18+, *Not in playlist*, *Still in playlist*, Video.
The menu still names every playlist mismatch.

| Label | `Source.video_state` | Meaning |
|---|---|---|
| Video | empty | Available. Dashed: a `replacement` stands in for a dead video; names stay those of the old one. |
| Not in playlist (orange) | empty | A YouTube playlist the song belongs to doesn't have its video (replaced only locally, removed on YouTube, or added to the playlist only in LibSync). From the last check (`untracked.mismatch`). |
| Still in playlist (orange) | empty | The song's video (or a former one) is in an imported YouTube playlist, but the song isn't in that playlist in LibSync. Also listed as untracked. |
| Video gone | `gone` | Deleted, private, channel terminated. The import snapshot keeps the song. |
| Blocked here | `blocked` | Not available in this country (also copyright blocks). |
| Members only | `members` | Channel members / Premium only. |
| 18+ | `age` | Needs an age-verified sign-in. Orange; green when downloaded, or when cookies and Deno are set (then it downloads). Not dead. |
| Local only (dashed, green) | `Track.local_only` | You said the audio file is enough: no video is needed, here or on YouTube, so no mismatch. A video left in a YouTube playlist is listed on the Import page ([sync.md](sync.md#the-list)). Without its file the song has the label it would have without the mark. |
| No Video | | No source linked (imported from a file without a link: [sync.md](sync.md#importing-files)). |
| Checking… | | A video check or source search is running. |

- Gone, blocked and members are dead (`Source.alive` false, `ytdlp.DEAD_STATES`): Audio File can't download.
  "Video gone (3)": sources found and waiting for your choice.
- The mismatch labels are *Unresolved state*, like possible duplicates. Replacing a video on YouTube only touches playlists the song is in, so a
  mismatch can remain.
- No action of another part changes the Video. Name resets go back to the song's own video (`library.names_source`:
  the preferred source, or the first non-replacement source), also when it is gone (its snapshot).

## Database
| Label | Stored as | Meaning |
|---|---|---|
| Incomplete | `incomplete` not empty | A service didn't respond and the others gave no sure answer: [below](#incomplete). Goes before the labels below. |
| Search DB | `db_status` empty, or `db_dirty` | Never searched, or something the search relied on changed. |
| Database | `matched` | An entry fits. |
| Unsure DB | `doubt` | An entry was found but something doesn't fit (length, version, the video names something else); the note says what. |
| Not in DB | `not_found` | Nothing found, or the found entry was marked wrong. |
| DB approved | `user_approved` | You said no entry is needed. No entry; searches skip the song. |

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
  songs). Songs with an entry or DB-approved are not touched; apart from your hints and locks they are not in *Search DB for edited songs*.
- The song page describes the found and each wrong entry ("Title · Artist · Album (2019) · 4:12", `Track.db_previews`,
  kept at each search). An older entry is read once when the page opens (`/tracks/{id}/entry-preview`, one counted call);
  nothing if offline. Anime song database entries have no preview.

## Incomplete
`matching._open_steps`, at the end of every search. `Track.incomplete` (`services/search_log.py`) keeps the open steps
and the services asked; `{}`: complete.

| Step (`http.step`) | Services | Open when |
|---|---|---|
| `names` (*Which song is it?*: the anime in the video title) | AnisongDB, AnimeThemes, ANN, Jikan, AniList | never itself: a silent one counts for the entry |
| `entry` | AcoustID, Deezer, iTunes, MusicBrainz, the description (YouTube) | no match, and one didn't respond |
| `anime` (category Anime; not if series and Info are locked) | AnisongDB, AniList | one didn't respond, or `entry` is open (searched with a guess). Not when the opening / ending found from the video is the entry's song and AniList responded |
| `producer` (credited only to voices) | VocaDB | it didn't respond |
| `latin` (names in Latin letters) | MusicBrainz (artist), iTunes and Deezer (title) | the artist or title is still only in Japanese script (not locked or hinted), and a service for it didn't respond |
| `cover` | cover images | the entry's cover (or the thumbnail that takes its place) couldn't be loaded because the service didn't respond. Not when there is none (404), you chose the cover, or the song has this very cover already |
| `details` (is the channel an artist) | | never: only listed |

- All responded and nothing found: Not in DB. A service is silent, another gives a match: Database. No entry and every
  service responded: the anime was looked up with unconfirmed names; that is not Incomplete, the Data note says it.
- The entry, names and cover the song had stay (*Databases unreachable*, above).
- Ends with a complete search, or when you approve without entry, remove the entry, mark it wrong or reset the song.
  *Automatic Data* doesn't end an open `entry` (it searches nothing). An open `cover` also ends with a cover loaded by
  *Automatic Cover*, your own or No Cover (`search_log.close`).
- Menu: "Incomplete search: AnisongDB did not respond" (several: "3 services"), *Show search logs* → the song page's
  section, there only while the song is incomplete. It lists the unverified fields with the reason
  (`search_log.unverified_fields`; not the ones you locked) and the services asked, step by step in the order asked.
- "Didn't respond" (`http.is_outage`): timeout, no connection, 5xx, 429, paused, budget used up; also an answer a music
  database lookup can't read. 404 / 400 are answers.

## Data
How far title, artist, series and Info can be trusted; judged at the end of every search (`matching.judge_data`,
`data_conflicts`).

| Label | Stored as | Meaning |
|---|---|---|
| Data (green) | `confident` | A matched entry fits the video and every name is readable. |
| Data (dashed) | `data_approved`, or DB approved | You approved the names. |
| Unsure Data (orange) | `conflict`, `unverified`, empty | The video says something else (title, artist, series, or no artist), a name is only in Japanese script (unless hinted/locked), the names are a best guess from an Unsure DB entry, nothing confirmed them, or not judged yet. |

A Data approval survives a search only if the judgement comes out exactly the same.

## Cover
| Label | `cover_source` | Meaning |
|---|---|---|
| Cover | `database` | Automatic: the matched entry's cover. Exists only while matched. |
| Thumbnail | `youtube` | Automatic: the video thumbnail (no matched entry). |
| My Cover | `manual` | Uploaded by you. |
| No Cover | `none` / empty | Chosen by you (dashed, green), or nothing could be loaded (orange, *Unresolved state*). |

Own covers (`matching.OWN_COVERS`) are never replaced by anything automatic.

## Audio File
Audio File (downloaded) · Download (not yet) · No Audio File (playlist page) · Audio File struck through (can't: no video, video dead, or 18+ without cookies).

## App start
No song is searched and no name, entry or cover of a checked song changes (`app.lifespan`). Only:
- interrupted jobs are marked failed (`jobs.mark_interrupted_jobs`);
- alternative names are tidied (`aliases.tidy`): titles of gone songs forgotten, two groups of one name or one anime
  joined, every group with a row for its library name ([aliases.md](aliases.md));
- a format cleanup job for artist/title not in the clean format yet (comma list, "feat." to artists; spelling only,
  never Search DB; not for names an undone clean-up put back: `app.artist_cleanup_needed`);
- `auto_check`: library folder and playlists compared ([sync.md](sync.md)): a known video can become gone (or back),
  a wrong link in a file is corrected; nothing imported;
- sound comparison for [possible duplicates](duplicates.md).

Before that, the server makes the daily backup and checks the in-use marker ([data-locations.md](data-locations.md)).

## When green turns orange
Only through something you do, or something going offline.

| Part | Turns orange when |
|---|---|
| Video | A playlist import or check, the daily account check, a download or *Check Video* finds it gone, blocked, members only or 18+. |
| Database | You edit title, artist, series or version; a search you start comes out differently; you remove / mark wrong / forget entries or reset the song. |
| Data | A search judges differently; you remove the Data approval or the entry. |
| Cover | You choose No Cover, or an automatic cover has no thumbnail to fall back on. |
| Audio File | The audio file is no longer where the app put it. |

Health checks: Video: the playlist listing (deleted/private/members), signed in a daily check of every video through
the YouTube account (also 18+), *Check Video*, a failed download ([sources.md](sources.md#how-a-video-is-checked)). Audio File: on every row render. Database entry: never; a deleted entry shows only when an action reads
it again ("no longer has the entry", nothing changes).

## What always holds
- DB approved and a database entry never exist together.
- The official cover only exists with a matched entry; names an entry gave never outlive it.
- Removing an entry by any way (remove, mark wrong, approve without entry, reset) drops the Data approval.
- Hints are overwritten only by a match, reset, *Automatic Data*, *Reset Song*; locks only by reset and *Reset Song*.
- Wrong DB entries are forgotten only by *Forget wrong DB Entries*, *Reset Song*, and adding that entry yourself.
- Nothing changes at app start or while a database is unreachable.
