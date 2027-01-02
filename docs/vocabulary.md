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
| The sound of a suggestion, kept to play it in the source window | **preview** | `preview_file` | |
| What deletes, once a day, what LibSync keeps only for a while | **daily clean-up** | `cleanup` | tidy, prune (UI) |
| What LibSync keeps in this computer's folder, with its sizes (Settings) | **Storage**; *Clear* deletes | `storage`, `clear` | cache, empty (UI) |
| ffmpeg, Deno, fpcalc | **program** | `tools`, `setup.Program` | tool (UI), dependency |
| Something optional LibSync can do once its steps are done (Settings, Setup) | its name ("Change your YouTube playlists"); **Ready**, **Optional** | `setup.Feature`, `setup.Step` | module, integration, API (UI) |
| A source marked as not this song | **wrong source** | `Source.rejected` | wrong song, wrong upload |
| A song whose audio file is enough: no video needed, not in YouTube playlists | **Local only** (label), *Mark as local only* | `local_only` | offline |
| A playlist with no YouTube playlist: without a link, or its link is invalid | **Local playlist** | `Playlist.only_here` | Local only (that is a song) |
| A playlist's link that YouTube calls private or deleted | **Invalid link** | `Playlist.gone` | broken |
| A video gone, blocked, members only, or 18+ and not downloadable | **inaccessible** (filter) | `inaccessible` | |
| A song with an orange or red state label (but Download), or a possible duplicate | **Unresolved state** (filter) | `unresolved` | needs fixing, action needed |
| A choice of songs in the Library | **filter** | `status`, `FILTERS` | tab |
| The window that shows sources one by one (`_picker.html`) | **source window** | picker | upload window |
| The file of a song on disk | **audio file**; the State part **Audio File** | `AudioFile`, `file` | file (UI, alone) |
| mp3 or opus: what a song's file is, and what the library makes | **file type**; the setting *Preferred file type* | `Config.audio_format`, `AudioFile.format`, `file_types` | codec, audio format (UI) |
| A song whose file doesn't have the library's file type | **Format** (label, filter) | `other_type`, label `format` | wrong format |
| Making a file of another type from the song's own file, without a download | **convert**, *Convert to mp3* | `job_convert`, `file_types.convert` | transcode, encode (UI, for the action) |
| Making songs equally loud without encoding them again | **normalize**, the setting *Normalize songs automatically* | `Config.normalize`, `normalize`, `mp3_gain`, `opus_gain`, `AudioFile.gain` | even volume, volume, ReplayGain (that is a tag) |
| Who uploaded a source | **channel** | `Source.uploader` (yt-dlp's name) | uploader (UI) |
| A database search of a song (`app.run_check`) | **search**, *Search DB* | check (`check_track`, `job_check_db`, `db_checked_at`) | check (UI, for a search) |
| A video YouTube never answered about: it may be gone | **Couldn't verify** (label) | `videos.unchecked` | unchecked, unverified (UI; those are names) |
| Asking YouTube whether a video is still there | **check**, *Check Video* | `check_video` | |
| A field you set: kept until a match / reset | **hint** (verb and noun: "hinted") | `hinted_fields` | edited by hand, manual, your edit |
| A field you set: kept until reset | **lock** (verb and noun: "locked") | `locked_fields` | edited by hand, manual, your edit |
| A song hinted or locked since its last search | **unsearched hints / locks** (filter) | `db_edited`, `newmarks` | edited song, changed song |
| Nightcore / slowed / instrumental… | **version** | `variant` | variant (UI; "variant" is only a spelling variant) |
| A database's record of a song | **entry**, *DB Entry* | `db_id`, entry | match (for the entry) |
| A search in which a service didn't respond and no other gave a sure answer | **Incomplete** (label), *Incomplete search* | `Track.incomplete`, open steps | unfinished, unavailable (UI) |
| The question of a job about a service that doesn't respond | **outage window** | `outages.Watch.ask`, `_outage.html` | |
| A database that fails now and then: its last request failed, it is asked again in the background | **flaky** (Services page) | `collector.flaky` | down (that is an outage) |
| The unanswered requests of a service; the songs that need them | **waiting list**; a song **waits** ("Waiting for VocaDB: 7 songs") | `collector._List`, `http.Waiting`, `SongWaits` | retry queue |
| Songs a job left open that a small job finishes later | **follow** ("12 songs follow at 04:24") | `follow_up`, `job_follow_up` | retry queue |
| AnisongDB refuses searches by song (Anime Music Quiz plays ranked), the rest of it works | **AnisongDB's song search is off** | `http.SONG_SEARCH_OFF`, `SongSearchOff` | outage, not responding |
| No service can be reached, the internet connection itself is gone | **no internet connection** | `connection`, `offline`, `outages.OFFLINE` | offline (UI; see Local only) |
| The question of a job that changes YouTube when the sign-in has ended | **sign-in window** | `sign_in.ask`, `_sign_in_window.html` | |
| How long a job still takes | **time left** | `time_left`, `Job.pace` | ETA, remaining time |
| What a service allows per day | **daily limit**; on the Services page **budget** | `Limit.per_day` | quota (UI) |
| What LibSync asks YouTube in 60 minutes at most | **hourly limit** | `Limit.per_hour`, `HourUsedUp` | |
| What the YouTube Data API counts it in | **units** | `Limit.units`, `cost`, `youtube_units` | |
| The services a search asked, on the song page | **search logs** | `http.AskLog`, `search_log` | |
| A title and artist from a matched entry, or locked | **verified**, unverified | `names_verified`, `search_log.unverified_fields` | |
| The video's picture as the automatic cover | **Thumbnail** (label) | `cover_source` `youtube` | |
| The picture inside an imported file | **File Cover** (label) | `cover_source` `file` | |
| Your own cover: uploaded, or a File Cover or Thumbnail you kept | **My Cover** (label), *Keep File Cover*, *Keep Thumbnail* | `cover_source` `manual` | |
| No cover could be loaded | **Missing Cover** (label) | no `cover_path`, `cover_source` empty | No Cover |
| No cover, by your choice | **No Cover** | `cover_source` `none` | Missing Cover |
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
