# Vocabulary

One word per thing. The UI (labels, tooltips, messages, job names) and the docs use the **UI word**; code
(identifiers, comments, docstrings) uses the **code name**. Neither borrows the other's word, or one of the
**not** words.

| Thing | UI word | Code name | Not |
|---|---|---|---|
| The song in LibSync, with everything it has (sources, names, entry, cover, audio file, History) | **Song** | `Track` | track (UI) |
| One upload or link of a song (YouTube, SoundCloud, Bandcamp…) | **source**, **source link** | `Source` | upload |
| The source a song uses (`library.preferred_source`); the first State part | **Video** (label), the song's video | `video`, `src` | upload |
| A source found by *Find another source*, not chosen yet | **suggestion** | `Source.suggested` | |
| A source marked as not this song | **wrong source** | `Source.rejected` | wrong song, wrong upload |
| A song whose audio file is enough: no video needed, not in YouTube playlists | **Local only** (label), *Mark as local only* | `local_only` | offline |
| A video gone, blocked, members only, or 18+ and not downloadable | **inaccessible** (filter) | `inaccessible` | |
| A song with an orange or red state label (but Download), or a possible duplicate | **Unresolved state** (filter) | `unresolved` | needs fixing, action needed |
| A choice of songs in the Library | **filter** | `status`, `FILTERS` | tab |
| The window that shows sources one by one (`_picker.html`) | **source window** | picker | upload window |
| The file of a song on disk | **audio file**; the State part **Audio File** | `AudioFile`, `file` | file (UI, alone) |
| Who uploaded a source | **channel** | `Source.uploader` (yt-dlp's name) | uploader (UI) |
| A database search of a song (`app.run_check`) | **search**, *Search DB* | check (`check_track`, `job_check_db`, `db_checked_at`) | check (UI, for a search) |
| Asking YouTube whether a video is still there | **check**, *Check Video* | `check_video` | |
| A field you set: kept until a match / reset | **hint** (verb and noun: "hinted") | `hinted_fields` | edited by hand, manual, your edit |
| A field you set: kept until reset | **lock** (verb and noun: "locked") | `locked_fields` | edited by hand, manual, your edit |
| A song hinted or locked since its last search | **unsearched hints / locks** (filter) | `db_edited`, `newmarks` | edited song, changed song |
| Nightcore / slowed / instrumental… | **version** | `variant` | variant (UI; "variant" is only a spelling variant) |
| A database's record of a song | **entry**, *DB Entry* | `db_id`, entry | match (for the entry) |
| A search in which a service didn't respond and no other gave a sure answer | **Incomplete** (label), *Incomplete search* | `Track.incomplete`, open steps | unfinished, unavailable (UI) |
| The question of a job about a service that doesn't respond | **outage window** | `outages.Watch.ask`, `_outage.html` | |
| No service can be reached, the internet connection itself is gone | **no internet connection** | `connection`, `offline`, `outages.OFFLINE` | offline (UI; see Local only) |
| The question of a job that changes YouTube when the sign-in has ended | **sign-in window** | `sign_in.ask`, `_sign_in_window.html` | |
| The services a search asked, on the song page | **search logs** | `http.AskLog`, `search_log` | |
| A title and artist from a matched entry, or locked | **verified**, unverified | `names_verified`, `search_log.unverified_fields` | |
| One label of the State column (Video, Search DB, Unsure Data, My Cover…) | **state label** | `.step` | flag |
| Series, game or album of a song | **series**; headers *Series / Game / Album*, short *Origin* | `series` | (`Source.origin` is where a source came from) |
| YouTube | **YouTube** | `youtube` | Youtube |

## Interchangeable
Either word, whichever is shorter or says more in that place:
- **source** / **source link** (*Add source link*, *Replace source link locally*: the link changes, the video on
  YouTube is untouched).
- **search** / **find** (*Search DB*, *Find another source*).

## Capitals
- In action names (`app.ACTIONS`), confirmation buttons and state labels the **part words** are capitalized: Video,
  Database / DB, DB Entry, Data, Cover, Audio File, and **Song** where it means the whole song (*Reset Song*, *Delete
  Song*, *Merge into this Song*). Other words are lower case: *Find another source*, *Mark wrong source*, *No Cover*.
- In running text (tooltips, notes, messages, docs prose) they are ordinary words: "the song's video", "its cover".
- **DB** in action names and state labels (*Search DB*, *Not in DB*, *DB approved*); **database** in running text and
  in the state label *Database*.
