# Videos and sources

A **Source** is one upload or link of a song (YouTube, SoundCloud, Bandcamp); the one in use is its Video. Its
metadata (title, channel, length, thumbnail, description) is snapshotted at import, so a dead video never loses the
song. Code: `services/videos.py`, `sources/ytdlp.py`, `metadata/archive.py`, `metadata/fingerprint.py`; tests
`tests/test_videos.py`. Video labels: [states.md](states.md#video).

## The length
`Source.duration` is YouTube's: whole seconds, usually rounded up. The downloaded file is up to 1 s shorter, so a
player (the file's own length) mostly shows one second less than the video.

## What YouTube's answer means
Decided only in `ytdlp.classify_error` / `read_video` (import, *Check Video*, download, adding a link). yt-dlp only
*warns* about an unplayable video when formats are optional: the warnings are judged too.
- gone: private, removed, terminated, copyright claim, "video unavailable", deleted. blocked: country / copyright
  block. members: members-only / Premium. age: "confirm your age".
- "This video is unavailable", with no reason: YouTube's whole answer for an id without a video, deleted long ago or never
  one (tried 2026-12-30; the answers are the same). A known video or a link: gone. An id only in a file's name: no link.
- "Try again later", "not a bot", 429, timeouts, no formats, network errors are **not an answer**: nothing changes.
  A video is never marked dead because YouTube was busy.
- A flat playlist listing shows only deleted / private / members-only (`entry_is_dead`), never blocks or age limits.

## 18+ and cookies
Cookies only where needed (`ytdlp.base_opts(cookies=True)`): an 18+ video (asked without them first) and a playlist
that can't be read otherwise. yt-dlp gets a fresh copy each time (`ytdlp.cookies_copy`; deleted after the call, `ytdlp.youtube_dl`): it rewrites the file and
drops cookies YouTube expired. Signed-in requests need YouTube's JavaScript challenge solved: `yt-dlp-ejs` (from
`yt-dlp[default]`) plus Deno (`tools.deno_path`, downloaded like ffmpeg). A failed 18+ download with cookies says
they may have expired or the account isn't age-verified. Firefox cookies can be read directly; Chrome/Edge need a
`cookies.txt` export (ideally from a private window, which then is closed).

## How a video is checked
| Way | When | Sees | Videos |
|---|---|---|---|
| Playlist listing (`untracked.compare` → `update_known`) | Import, *Check now*, automatic check (app start, Import page; playlists not read for 6 h) | gone (deleted, private, terminated), members only, back again | those in an imported playlist |
| YouTube account (`videos.check_with_account`, `youtube_account.video_states`) | Signed in only: in the same check job, once a day (`local_dir()\videos-checked.txt`), and on every *Check now* | gone (missing, private, source deleted/rejected), blocked in your country, 18+, back again | every source the songs use or keep (not suggestions or wrong ones) |
| yt-dlp per video (*Check Video*, a download) | On request | everything, also country blocks | the chosen songs |

The account check costs 1 unit per 50 videos. Country blocks (`contentDetails.regionRestriction`, `youtube_account.blocked_in`)
are judged for `Config.region()`: the setting *Your country* (Settings → This computer → App; a dropdown of country names
you can type into, stored as the ISO code, `countries.py`), else this computer's
Windows region (`config.windows_country`); with neither known it leaves "blocked" alone. It can't see members-only
videos and leaves that state alone; a video already dead keeps its state and reason. Changing the country makes the
next automatic check run again. A refused or failed call changes nothing (the job
message says why) and the check is tried again at the next start. Newly dead videos mark their song for review, as
the playlist listing does. Not signed in, country blocks and 18+ show up only at a download or *Check Video* (yt-dlp judges blocks by where the
computer actually is).

## Check Video (`videos.check_video`)
One call per source of the song; stores the state. Gone / blocked / members → dead, song marked for review; back →
Video. Names don't change, except:
- **Gone before LibSync saw it** (import names it "Unavailable video (id)", `videos.PLACEHOLDER_TITLE`): title, channel,
  length and description come from the Wayback Machine (`metadata/archive.py`): the saved copies of the watch page,
  then a binary search for the newest copy that still shows the video (newer copies were saved after it died; at most
  ~10 reads). The reason names the copy's date. The song then gets names from that title and is searched. Nothing
  found: stays "Unavailable video" for you to name.
- A playlist import runs it at once for new songs whose video is already gone.

## Find another source (`videos.find_sources`)
Offered for a dead, 18+ or missing video; "Show alternative sources (n)" once there are some. On the song
page always; *Find more sources* (beside it, and on the last one in the source window) searches again and keeps the ones there are.
- **"The video"** in every rule is the song's own video (`library.names_source`), even when gone or replaced. A
  replacement only gives the audio.
- **Searches:** yt-dlp, flat, one call each, at most three, until three sources fit: artist + title (+ version), the own
  video's title, "series theme title" for anime songs.
- **Fits** when: length within **3 s** of the song's file (else of its video); same version by the title parser
  (`detect_variant`); names the title or an artist in any script, or has the own video's title; not already a source
  of another song or a wrong source.
- **Order:** title 3, artist 1.5, own video's title 2; label / artist channel ("- Topic", "Official") +1.5; closer
  length; −3 per word that makes it something else (cover, live, nightcore, slowed, karaoke, instrumental, fandub, amv…)
  unless the song or its video says it too.
- **Sound** (`fingerprint.similarity`, songs with a file, needs fpcalc): first two minutes, `fpcalc -raw`, share of
  equal bits at the best shift up to 10 s; local, no AcoustID call. **≥ 90 % = same recording.** Measured: same source
  99.8 %, official source of the same recording 93 %, a 90 s TV edit 86 %, another version 77 %, another song ~50 %.
- **Nothing is used on its own:** names, length and version choose; the sound only adds the percentage. You choose.
- Actions box (several songs; only those whose video is gone, 18+ or missing and that have no sources to show yet): searches, fetches the first source of
  each and compares; nothing is replaced, the sources wait in each song's Video menu.

## Slow servers
YouTube decides which server sends a file. Some never answer, others (seen 2027-01-01: `sn-hp57…`, `sn-ajhp55…`, 120 ms away) send 7-40 KB per
second, so one song takes minutes. Every address names a second server (`mn`); there the same file came with 3-5 MB per second.
- `ytdlp.download`: slower than `SLOW` = 200 KB/s for `SLOW_FOR` = 4 s, or silent: the rest comes from the other server (`other_servers`); no new
  question to YouTube. The last server isn't given up for being slow: your own connection may be it. The log names both.
- Servers of the same place (`_place`: `sn-ajhp`) come last for an hour (`SLOW_KEPT`): only the first file pays for finding out.
- Refused (403) or no server answers: YouTube is asked once more, without the choice of IPv4.

## The source window (`_picker.html`, `app.picker_*`)
One source at a time (`videos.alternatives`): first the song's own sources (before an Undo, imported, your links),
then found ones, best first; never wrong or dead ones. Shows thumbnail (opens YouTube), channel, length, "Sounds the
same as your file (93 %)", an audio player, and *Your file* below when there is one (one pauses the other).
- **Preview audio** (`videos.fetch_preview`): the source's best audio unconverted (`bestaudio/best`), kept in
  `local_dir()\staging\previews` until the [daily clean-up](data-locations.md#the-daily-clean-up), played by LibSync (YouTube's embed refuses many sources). Slow servers:
  [below](#slow-servers).
- **In the background** (`app.job_compare_sources`): the first source's audio is fetched once the search is done,
  window open or not; with a file it is compared, then the others. Without a file the others are fetched when shown.
  A source that couldn't be compared says why (`Source.sound_note`, not its video's reason) and is tried again the
  next time the window opens; an 18+ source is compared like any other.
- **Pictures** load straight from YouTube. After the first preview the same job saves the thumbnails of all found sources
  (`videos.save_thumbnails`, `local_dir()\cache\thumbnails`): the cover of the one you choose, and the window's picture only
  if YouTube's doesn't load. One of a source no longer suggested is deleted after a day.
- No sources yet: YouTube is searched first; the window can be closed meanwhile. Nothing found: YouTube search in the
  browser and a field for a link.
- **Keep my file / Overwrite it with the source's audio** (only with a file; default keep) applies to both Replace
  buttons and to a link.
- **Replace Video on YouTube:** swaps it in the YouTube playlists ([youtube-account.md](youtube-account.md#replacing-a-video)),
  then as *Replace source link locally*. Refused → nothing changes, the window says why. Greyed out with the reason when
  not signed in or no playlist has the old video.
- **Replace source link locally:** LibSync only; window closes, page reloads. The song is *Not in playlist*; the old video is
  untracked while it is in the YouTube playlist.
- **Show next / Previous source:** only look. **Find more sources** (on the last one): YouTube is searched for ones the
  song doesn't have; the ones seen stay, the window goes on with the first new one (`picker?after=<last seen>`).
- **Mark wrong source:** the one shown goes to [Wrong sources](#wrong-sources); then the next one, else the one before;
  none left: YouTube is searched.

## Choosing a source (`videos.use_source`)
From the window, a pasted link (*Add source link*), or *Show source* on the song page (any source or suggestion, also one that
is gone: the same window, without a preview).
- The video it takes over from is gone or 18+: a **replacement** (`Source.replacement`, names stay). The song's first
  source is never a replacement (choosing it is going back). Otherwise the new video gives the names (Not in DB → Search DB).
- Other found sources are discarded (Undo brings them back); wrong sources kept.
- Then as an import (`app.refresh_after_pick`): the song is searched (names from its own video) and the automatic
  cover follows (entry's, else the new thumbnail; none to be had: the old video's goes, Missing Cover). Own covers stay. This lookup is part of the same History entry:
  **Undo** brings back the previous source, names, entry, cover, file and the discarded sources ([history.md](history.md)).
- **The file:** a song without one gets it from the kept preview, converted (`download.usable_preview`; opus only
  when the preview is that stream, else *Download*). With a file: kept, unless *Overwrite*: the new file is made first,
  Undo brings the old one back ([kept or downloaded again](history.md#kept-covers-and-files-this-computer)); on failure the old file
  stays and the jobs panel says why.
- `AudioFile.source_id` remembers which source the sound came from (*Your file* under Sources; no percentage for the one in use).
- **No internet connection:** the video changes, the file is made if its audio is already here, the cover comes from the saved
  thumbnail. The search is left for later: *Search DB*, not Incomplete (`app.lookup_after_pick`). *Replace Video on YouTube*
  is refused.
- A source of another song is refused; an unplayable one says why.

## Wrong sources
*Mark wrong source* (song page, source window; `app.mark_wrong_source`, `Source.rejected`): moves to Wrong sources, never suggested or used again; if it was the video, the song
has none until you choose. *Forget* / *Forget wrong sources* take the marks back (own sources back under Sources,
found ones under Suggestions). Song page lists **Sources** (star: in use), **Suggestions**, **Wrong sources**.
