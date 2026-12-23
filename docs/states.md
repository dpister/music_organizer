# Song states

The **State** column shows five independent parts: Video, Database, Data, Cover, File. An action on one part often
changes another: the actions are in [actions.md](actions.md) (Video actions: [uploads.md](uploads.md)). The row and
the song page share the markup (`templates/_pipeline.html`). Library tabs built from these states: [ui.md](ui.md#library-tabs).

## Video
One label, the first that fits: gone / blocked / members only, 18+, *Not in playlist*, *Still in playlist*, Video.
The menu still names every playlist mismatch.

| Label | `Source.video_state` | Meaning |
|---|---|---|
| Video | empty | Available. Dashed: a `replacement` stands in for a dead video; names stay those of the old one. |
| Not in playlist (dashed, green) | empty | A YouTube playlist the song belongs to doesn't have its video (replaced only locally, removed on YouTube, or added to the playlist only in LibSync). From the last check (`untracked.mismatch`). |
| Still in playlist (dashed, green) | empty | The song's video (or a former one) is in an imported YouTube playlist, but the song isn't in that playlist in LibSync. Also listed as untracked. |
| Video gone | `gone` | Deleted, private, channel terminated. The import snapshot keeps the song. |
| Blocked here | `blocked` | Not available in this country (also copyright blocks). |
| Members only | `members` | Channel members / Premium only. |
| 18+ | `age` | Needs an age-verified sign-in. Orange; green when cookies and Deno are set (then it downloads). Not dead. |
| No video | | No upload linked (imported from a file without a link: [sync.md](sync.md#importing-files)). |
| Checking… | | A video check or upload search is running. |

- Gone, blocked and members are dead (`Source.alive` false, `ytdlp.DEAD_STATES`): tab *Video gone*, File can't download.
  "Video gone (3)": uploads found and waiting for your choice.
- Neither mismatch label is in *Needs fixing*. Replacing a video on YouTube only touches playlists the song is in, so a
  mismatch can remain.
- No action of another part changes the Video. Name resets go back to the song's own video (`library.names_source`:
  the preferred upload, or the first non-replacement upload), also when it is gone (its snapshot).

## Database
| Label | Stored as | Meaning |
|---|---|---|
| Check DB | `db_status` empty / `unavailable`, or `db_dirty` | Never searched, databases unreachable, or something the search relied on changed. |
| Database | `matched` | An entry fits. |
| Unsure | `doubt` | An entry was found but something doesn't fit (length, version, the video names something else); the note says what. |
| Not in DB | `not_found` | Nothing found, or the found entry was marked wrong. |
| DB approved | `user_approved` | You said no entry is needed. No entry; searches skip the song. |

- **Has an entry:** Database, Unsure, or Check DB with an old `db_id`.
- **Databases unreachable** (`unavailable`): `app.run_check` puts back every Track column as it was before the check;
  a song without an entry keeps only `app.OFFLINE_COLUMNS` (its Database state says the check couldn't be done). A new
  column is covered without being listed. (Not a rollback: that would also undo what the caller did before.)
- **Wrong DB entries** (`db_rejected`): left out of every search of this song; listed on the song page.
- **Not in DB → Check DB** when a new search could find something (`matching.might_be_found_now`): you edit title,
  artist, series or variant; the song is downloaded (with an AcoustID key: the search can listen); another upload becomes
  its video (not a replacement); wrong entries are forgotten; an AcoustID key is entered for the first time (downloaded
  songs). Songs with an entry or DB-approved are not touched; apart from your edits they are not in *Recheck changed songs*.
- The song page describes the found and each wrong entry ("Title · Artist · Album (2019) · 4:12", `Track.db_previews`,
  kept at each search). An older entry is read once when the page opens (`/tracks/{id}/entry-preview`, one counted call);
  nothing if offline. Anime song database entries have no preview.

## Data
How far title, artist, series and Info can be trusted; judged at the end of every search (`matching.judge_data`,
`data_conflicts`).

| Label | Stored as | Meaning |
|---|---|---|
| Data (green) | `confident` | A matched entry fits the video and every name is readable. |
| Data (dashed) | `data_approved`, or DB approved | You approved the names. |
| Data? (orange) | `conflict`, `unverified`, empty | The video says something else (title, artist, series, or no artist), a name is only in Japanese script (unless hinted/locked), the names are a best guess from an Unsure entry, nothing confirmed them, or not judged yet. Tab *Data to check*. |

A Data approval survives a search only if the judgement comes out exactly the same.

## Cover
| Label | `cover_source` | Meaning |
|---|---|---|
| Cover | `database` | Automatic: the matched entry's cover. Exists only while matched. |
| Thumbnail | `youtube` | Automatic: the video thumbnail (no matched entry). |
| My thumbnail | `thumbnail` | The thumbnail, chosen by you. |
| My cover | `manual` | Uploaded by you. |
| No cover | `none` / empty | Chosen, or nothing could be loaded (*Cover missing* tab unless chosen). |

Own covers (`matching.OWN_COVERS`) are never replaced by anything automatic.

## File
File (downloaded) · Download (not yet) · File struck through (can't: video dead, or 18+ without cookies).

## App start
No song is searched and no name, entry or cover of a checked song changes (`app.lifespan`). Only:
- interrupted jobs are marked failed (`jobs.mark_interrupted_jobs`);
- one-time fixes of data saved by older versions, each once per library (`migrations.run`, [migrations.md](migrations.md));
- alternative names are tidied (`aliases.tidy`): clean series names, junk and
  multi-artist names forgotten, two groups of one name joined, series groups tied to their AniList id
  ([aliases.md](aliases.md));
- a format cleanup job for artist/title not in the clean format yet (comma list, "feat." to artists; spelling only,
  never Check DB; not for names an undone clean-up put back: `app.artist_cleanup_needed`);
- `auto_check`: library folder and playlists compared ([sync.md](sync.md)): a known video can become gone (or back),
  a wrong link in a file is corrected; nothing imported;
- sound comparison for [possible duplicates](duplicates.md).

Before that, the server makes the daily backup and checks the in-use marker ([data-locations.md](data-locations.md)).

## When green turns orange
Only through something you do, or something going offline.

| Part | Turns orange when |
|---|---|
| Video | A playlist import or check, the daily account check, a download or *Check Video* finds it gone, blocked, members only or 18+. |
| Database | You edit title, artist, series or variant; a search you start comes out differently; you remove / mark wrong / forget entries or reset the song. |
| Data | A search judges differently; you remove the Data approval or the entry. |
| Cover | You choose No cover, or an automatic cover has no thumbnail to fall back on. |
| File | The file is no longer where the app put it. |

Health checks: Video: the playlist listing (deleted/private/members), signed in a daily check of every video through
the YouTube account (also 18+), *Check Video*, a failed download ([uploads.md](uploads.md#how-a-video-is-checked)). File: on every row render. Database entry: never; a deleted entry shows only when an action reads
it again ("no longer has the entry", nothing changes).

## What always holds
- DB approved and a database entry never exist together.
- The official cover only exists with a matched entry; names an entry gave never outlive it.
- Removing an entry by any way (remove, mark wrong, approve without entry, reset) drops the Data approval.
- Hints are overwritten only by a match, reset, *Fill in Data automatically*, *Reset Song*; locks only by reset and *Reset Song*.
- Wrong DB entries are forgotten only by *Forget wrong DB Entries*, *Reset Song*, and adding that entry yourself.
- Nothing changes at app start or while a database is unreachable.
