# Audio work: faster downloads, conversion, even volume (not built)

Written 2027-01-01. Takes over *Multithreaded jobs*, *Conversion in the app* and *Volume normalisation* from
[open.md](open.md). One set of parts for everything that runs ffmpeg or fpcalc over many songs, built in
[steps](#steps) that each work on their own.

## Decided
- The library stays **mp3**.
- Conversion only **to mp3**. An mp3 never becomes m4a or opus (that loses quality twice): those songs get
  *Re-download as …* instead.
- A song whose audio file isn't in the format of the settings gets the orange label **Format** in the Audio File part.
- **Even volume changes the audio itself**, so a file plays at the right volume in every player. No volume tags
  (ReplayGain) a player has to understand.
- Not threaded: searches ([matching-rework.md](matching-rework.md), section 7), tags, renaming, database writes, playlist
  export, several YouTube downloads at once. [Measured](#measured): nothing to gain, or a service's limit sets the pace.

## Measured
On this computer (32 threads), 187 files; downloads 2026-12-25, the rest 2027-01-01.

| Per song | One at a time | Several at once |
|---|---|---|
| Video details + transfer | 1.7-2.3 s | no gain: `LIMITS["youtube"]` allows 25 calls / min = one per 2.4 s |
| Conversion to mp3 | 2.7 s | 2: 1.6 s · 4: 0.64 s · 8: 0.43 s |
| Loudness, on its own | 0.88 s | 6: 0.18 s |
| Loudness, during a conversion | + 0.13 s | |
| Fingerprint (fpcalc) | 0.15 s | 4: 0.05 s · 8: 0.03 s |
| Rename + tag a changed song | 0.025 s | not worth it |
| Playlist export (all 185 entries) | 0.2 s in total | not worth it |

- A download takes about 5 s per song today, 2.4 s with the conversion beside it.
- Loudness (LUFS: how loud a whole song sounds; closer to 0 is louder), target -14: 171 of 187 songs are too loud, 8 fit,
  8 are too quiet. Most are near -7. 157 peak above 0 dB, where a player may cut the tops off (distortion);
  turning them down ends that.
- Changing the gain values of 8 mp3s: all within 0.7 dB of -14, no decoding error, 0.02-0.04 s per song in plain Python; taken back,
  the files were the same byte for byte.
- 185 files are mp3, one is m4a, one opus.

## The parts

### A. Hourly limit for YouTube (`metadata/http.py`)
Needed first: faster downloads only reach YouTube's limit sooner. The yt-dlp wiki gives about 300 videos / hour
without a sign-in; today's 5 s per song is already 720 / hour.
- `Limit.per_hour` (rolling 60 min), `youtube`: 300. Every `acquire("youtube")` counts, also searches and playlists.
- The times of the last hour's calls go into `api_usage.json`, so a restart doesn't forget them.
- **Don't reserve a slot an hour ahead.** `acquire` reserves the next slot and then waits; `_last_call` would push every later
  call behind it. When the hour is used up: wait first, then ask again for a slot.
- **Some calls stay free** (`HOUR_RESERVE` = 30) for the quick lane and the pages: only jobs of the other lanes stop at
  270. A page (`app.py`, *Add source link* reads the video in the request) never waits for the hour: `LimitReached`, with the
  time it goes on.
- A waiting job shows "YouTube's hourly limit: goes on at 14:32", doesn't count the wait as its speed (`time_left.paused`),
  stops at once on ✕ Stop, and opens no outage window.
- Effect: up to 270 songs run at full speed, longer jobs settle at one song per 13 s whatever else is built.

### B. Audio lane (`services/jobs.py`)
A third lane beside long and quick, for jobs that work on audio files: kinds `download`, `convert`, `volume`,
`duplicates`, `sound`. A download no longer waits behind a search (188 songs: about 34 min for both instead of 50).
One lane for all of them, so the computer never runs two sets of ffmpeg for bulk jobs.

What assumes a single bulk lane today:
- `_may_start`: `EXCLUSIVE` jobs wait until the other lanes are idle; with two busy bulk lanes that may never happen. New: while
  one waits, no other job starts.
- `_keep_awake`: per thread, so both bulk lanes ask for it.
- `outages._job_ended(idle)` forgets your answers when the long lane is empty. New: when both bulk lanes are.
- `outages.question()` and the outage window know one question. Two jobs can ask at once: one window after the other, the
  second when the first is answered; its `ASK_FOR` starts when it is shown.
- `ytdlp.cookies_copy` writes one `cookies-in-use.txt`. New: one per thread, deleted after the call. (Possible
  today between the long and quick lane.)
- `jobs.running()` (launcher, tray): only the first job; `running_label` already names all.

### C. Work beside the job (`services/beside.py`, new)
One helper for downloads, conversions, loudness and fingerprints. A song goes through three stages:

| Stage | Where | May |
|---|---|---|
| **prepare** | the job's thread | database, online calls; puts the input into `local_dir()\staging\<song id>` |
| **work** | a pool | run one program (`procs`) on files in staging. No database, no online call, no library file, no `ctx` |
| **finish** | the job's thread | check the song, move the file, tags, History, commit |

```python
with beside.Work(ctx, at_once=2, ahead=3) as work:   # ahead: songs prepared and not finished
    for done, tid in outages.songs(ctx, ids, ...):
        work.add(tid, prepare(tid), convert)         # waits while `ahead` songs are open; finishes those that are ready
```

- Online calls stay on the job's thread, so `outages.songs`, `http.asking`, `http.counting` and `replay.guard` (all
  thread-local) work as they are. Everything is written by one thread.
- `track_scope` lasts from prepare to finish, so it must be possible to open and close it without a `with` block.
- **No deadlock:** two lanes can now each hold several songs and wait for one of the other's. Rule: before waiting for a
  song another lane has, finish all open ones.
- **Stop:** programs run through a new `procs.run_stoppable` (`popen`, asks `jobs.check_stop` every 0.2 s, ends the program).
  `check_stop` knows its job by a thread-local: the pool's threads get it. Open songs are dropped, staging is cleared, those songs
  stay as they were. The message counts finished songs.
- Progress, `Job.pace` and "N of M" count finished songs, not prepared ones.
- Before a wait (outage window, hourly limit, no connection) the open songs are finished.
- A song's failure is that song's: the others go on.

### D. Downloads (`sources/download.py`, `app.job_download`)
`download_track` is split into:
1. `fetch`: yt-dlp **without** its postprocessor, plus the thumbnail. What YouTube says about a dead video is saved here in a
   short session of its own.
2. `convert`: ffmpeg, as `_convert_preview` does already; kept previews start here.
3. `file_it`: inside `history.action`, what comes after the conversion today.

- `download_track` stays as the three in a row, for `job_after_pick` (one song).
- `job_download`: 1 = prepare, 2 = work with 2 at once, 3 = finish.
- mp3: same arguments as today (`libmp3lame -q:a 0`). m4a / opus: copied if the stream is that codec, else encoded; yt-dlp decides that
  today, `_FFMPEG_ARGS` only copies.
- **Before finish**, read again: does the song exist, is its video still the one that was fetched, has it got a file
  meanwhile (without *Re-download*)? Otherwise the result is thrown away and the song counted as skipped.

### E. Format label and conversion
**Label** (Audio File part, `_light_view`): the file's format isn't `Config.audio_format`. Worked out on each render from
`AudioFile.format` (empty: the path's extension), nothing stored.

| Label | When |
|---|---|
| **Format** (orange) | Another format, and it can be converted or downloaded again. *Unresolved state*. Tooltip: "opus; the library's format is mp3". |
| **Format** (dashed, green) | Another format, and neither is possible (an mp3, the video is gone). Nothing to resolve, as with [local playlists](../states.md#local-playlists). |

Filter: a new part *Audio File* with *Format* (`FILTERS`), so the songs can be chosen and converted together.

**Actions**

| File | Settings | Offered |
|---|---|---|
| m4a, opus | mp3 | **Convert to mp3**; *Re-download as mp3* |
| mp3 | m4a, opus | *Re-download as …* |
| m4a ↔ opus | | *Re-download as …* |

- *Convert to mp3* (`ACTIONS["convert"]`, `job_convert`): menu of the label, song page, Actions box. Offline, no YouTube call.
  The result is as good as a download as mp3: both are made from the same kind of stream.
- *Re-download as …* is `job_download(again=True)`, greyed out with the reason without a working video. When the file's
  sound isn't from the song's video (`AudioFile.source_id` empty or another source), the confirmation says that the sound may change.
- Prepare copies the file into staging: ffmpeg never holds the library's file open, so tags and renames meanwhile aren't blocked.
  Finish checks that the song still has the same `AudioFile` (source, format).
- The old file goes to `history.keep_file`, so Undo brings it back. Kept 30 days: the confirmation of a bulk conversion says how
  much space that takes (all 187 songs: 1.4 GB).
- Entry, names, cover, sources and playlists stay. `fingerprint` is emptied, as after a download.
- **Changing the setting converts nothing.** The Settings page says how many songs have another format and links to the filter.
- An import keeps the file as it is; it gets the label.

### F. Even volume
Every mp3 of the library is brought to about -14 LUFS, the level streaming services use.

**How** (`metadata/mp3_gain.py`, new): an mp3 is a row of short frames, each with a gain value the decoder multiplies by. Adding the same
number to all of them makes the song louder or quieter. Nothing is encoded again, so **no quality is lost** and it can
be taken back exactly. One step is 1.5 dB, so a song ends at most 0.75 dB from the target, which is hardly heard.
- Not ffmpeg's `loudnorm` / `volume`: they would encode the existing mp3s a second time. `loudnorm` may also flatten the
  difference between quiet and loud parts of a song; this never does.
- Mono and stereo, MPEG 1 and 2, variable bitrate; the Xing / LAME frame at the start is skipped. A file with a checksum per frame (rare)
  gets it recalculated. If a value would leave 0-255, fewer steps are taken for the whole song: only then is it reversible.
  A file the parser doesn't understand all through stays as it is.
- **Quiet songs** are turned up only until their peak reaches -1 dB (6 of the 8 stop there, still a little quiet), and by 12 dB at most (a
  nearly silent recording would only become loud noise).

**Measure first, always.** ffmpeg's `ebur128` gives loudness and true peak. It answers "does it need it?", and a song that
fits is left alone, so running it twice changes nothing.
- A conversion measures on the way (one ffmpeg run); then the steps are applied in staging, before the file is in the library.
- Files without a conversion (today's library, imported mp3s): `job_volume` in the audio lane, 4 at once, about a minute
  for 187 songs. Prepare copies the file to staging, work measures it, finish writes the gain through `safe_files`.

**Remembered** in the file's `LIBSYNC` tag and in `AudioFile.gain`: the steps taken (0: measured, it fits; none: never looked at).
- An import without it counts as not evened out: it is measured.
- An import with it is measured too (0.9 s): the mark says what can be taken back, not that the file is still right (another
  program may have changed it).
- `gain` belongs in `history.FILE_COLUMNS`: an Undo that brings an old file back brings its value too. A new file starts without one.

**When:** setting *Even volume* (library setting, off at first). Turning it on asks, then starts `job_volume` for every song without
`gain`; afterwards downloads, conversions and imports do it by themselves. Turning it off offers to take the steps
back. Never at app start. No History entry per song: like a renamed file, it follows a setting and is taken back there.

m4a and opus files aren't touched: they get the [Format label](#e-format-label-and-conversion), and the right volume with *Convert to mp3*.

### G. Fingerprints (`duplicates.check_sound`)
The missing ones through C, 4 at once. 187 songs on a first run: 28 s → 9 s.

## Steps
Each one leaves the app working, with its tests and docs, and is its own commit.

| # | What | Size | Needs |
|---|---|---|---|
| 1 | A: hourly limit | small | |
| 2 | B: audio lane | medium | |
| 3 | C + D: work beside the job, downloads | large; the core | 1 |
| 4 | G: fingerprints | small | 3 |
| 5 | E: format label, *Convert to mp3* | medium | 3; 2 to run beside a search |
| 6 | F: even volume | medium | 3 |

D's `convert` returns a result object from the start, so that F adds loudness and peak to it without another rebuild.

## Tests
Without network and without real conversions: `procs` replaced by a fake program that can be held, fail or write a file.
- **A:** the 271st call of a bulk job waits, a quick one doesn't; a page gets `LimitReached`; a waiting job doesn't delay
  the quick lane; the count survives a restart; Stop ends the wait.
- **B:** a download runs while a search runs; the same song in both waits; a move starts although both lanes get new jobs; two
  outage windows one after the other; answers are forgotten only when both lanes are empty.
- **C:** never more than `ahead` open songs; finishing in any order; Stop with open songs leaves them as they were and no staging
  behind; two jobs holding each other's next song both end; a failing song doesn't stop the others; the pool's work never opens a
  session (the fixture raises).
- **D:** song deleted, video changed or file added during the conversion; Undo of a *Re-download*; the last downloads are finished
  before an outage window opens. The existing download tests replace `app.download_track`: they move to the three stages.
- **E:** label and filter per format and setting; the green dashed case; Undo brings the old file back; mp3 → opus is never converted.
- **F:** small real mp3s in `tests/` (mono, stereo, MPEG 2, with checksum): the right frames change, taking back gives the same bytes, a
  damaged file stays as it is; quiet songs stop at the peak; a second run changes nothing; an import with and without the mark; Undo
  of a *Re-download*.
- **By hand, once:** the same 50 songs downloaded before and after step 3 (time, same lengths, same bitrate); then a bulk download
  beside a bulk search, with the page open.

## Docs to change with it
[jobs.md](../jobs.md) (lanes, work beside the job, stopping) · [apis.md](../apis.md) (hourly limit) ·
[outages.md](../outages.md) (two jobs asking) · [files.md](../files.md) (conversion, even volume, the `LIBSYNC` mark) · [states.md](../states.md) (Format) ·
[actions.md](../actions.md) (*Convert to mp3*) · [ui.md](../ui.md) (filter) · [history.md](../history.md) (kept files) ·
[vocabulary.md](../vocabulary.md): rows for **Format** (label) and **even volume** first · `AGENTS.md`: the rule that work
beside a job touches neither database nor network.

## Later (not part of this)
Removing silence and intros: [open.md](open.md#files). They need the parts above, and loudness should be measured after a cut.

## Left open
**mp3s you want to keep in an opus library:** the label stays orange while the video is there. A *Keep Format*, like
*Keep File Cover*, only if that comes up; with mp3 as the format it can't.
