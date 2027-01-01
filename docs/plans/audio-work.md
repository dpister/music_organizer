# Audio work: faster downloads, file types, normalizing (steps 1 to 4 built)

Written 2027-01-01. Takes over *Multithreaded jobs*, *Conversion in the app* and *Volume normalisation* from
[open.md](open.md). One set of parts for everything that runs ffmpeg or fpcalc over many songs, built in
[steps](#steps) that each work on their own.

## Decided
- The library holds **mp3 and opus**, nothing else. The setting *File type* is one of them; no m4a any more.
- Everything else you import is converted to the chosen type, after a warning. mp3 and opus stay what they are, whatever is chosen.
- LibSync never converts an mp3 to opus: the way back is downloading again, or the old file where it is kept (songs without a working video).
- **Normalizing** (never "even volume") brings songs to the same loudness by itself, for both types, without encoding the sound again, and can be taken
  back exactly. No label for it. All songs equally loud matters, not how loud.
- No volume tags (ReplayGain, `R128_TRACK_GAIN`): a player may ignore them, or add something of its own ([F](#f-normalizing)).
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

- A download took about 5 s per song with the conversion after it; 2.4 s is the least YouTube's limit allows.
- Loudness (LUFS: how loud a whole song sounds; closer to 0 is louder), target -14: 171 of 187 songs are too loud, 8 fit,
  8 are too quiet. Most are near -7. 157 peak above 0 dB, where a player may cut the tops off (distortion);
  turning them down ends that.
- Changing the gain values of 8 mp3s: all within 0.7 dB of -14, no decoding error, 0.02-0.04 s per song in plain Python; taken back,
  the files were the same byte for byte.
- All 185 songs are mp3 (2027-01-01). YouTube had opus for all of 24 songs looked at.

## The parts

### A. Hourly limit for YouTube (`metadata/http.py`)
Needed first: faster downloads only reach YouTube's limit sooner. The yt-dlp wiki gives about 300 videos / hour
without a sign-in; today's 5 s per song is already 720 / hour.
Built: [apis.md](../apis.md#youtubes-hourly-limit).

### B. Audio lane (`services/jobs.py`)
Built: [jobs.md](../jobs.md), [outages.md](../outages.md#the-outage-window). `convert` and `volume` join `jobs.AUDIO_KINDS` when they are built.

### C. Work beside the job (`services/beside.py`)
Built: [jobs.md](../jobs.md#work-beside-the-job).

### D. Downloads (`sources/download.py`, `app.job_download`)
Built: [files.md](../files.md#audio-files).

### E. File types and conversion
**Imports**

| File | Setting mp3 | Setting opus |
|---|---|---|
| mp3, opus | stays | stays |
| Lossless: flac, wav, aiff, m4a with ALAC | → mp3 | → opus |
| Other lossy: m4a, aac, ogg, wma | → mp3 | → opus |

- mp3: V0, as downloads (`libmp3lame -q:a 0`). opus: 160 kbps (ffmpeg's default of 96 is too little).
- **Warning** before the import, only if something is converted: how many files, to what, and what is lost: lossless "a little, hardly to be heard", lossy "a second
  time". With the two kinds counted apart.
- Names, cover, link and `LIBSYNC` are read from the file you gave before the conversion (`tagger.read_tags`: new for flac, ogg, wav, aiff, wma; reading only).
- Picked files: yours stays where it is. A file in the library folder goes to the Recycle Bin after the conversion; the warning says so (a lossless one may
  be your only perfect copy). The list of untracked files shows these types too.
- A file ffmpeg can't read (copy protection) isn't imported, with the reason. Conversions run beside the job (`services/beside.py`).

**Downloads:** mp3 as today. opus: YouTube's stream, copied. No opus there: the best other stream is converted to opus, and the song's History says so.

**Label Format** (Audio File part, `_light_view`): the file's type isn't the chosen one. Worked out on each render.

| Label | When | Menu |
|---|---|---|
| orange, *Unresolved state* | It can be converted, restored or downloaded again; also a file you imported | what applies of the actions below |
| dashed, green | Nothing can be done: an mp3 in an opus library whose video is gone or that has none | why |

Filter: a new part *Audio File*. **Changing the setting converts nothing**; Settings says how many songs have the other type and links to the filter.
A library set to m4a becomes opus. Re-downloaded files follow the setting, so the label goes.

**Actions**

| File | Setting | Offered |
|---|---|---|
| opus | mp3 | *Convert to mp3*, *Re-download as mp3* |
| mp3 | opus | *Restore opus file* while the old one is kept, else *Re-download as opus* |

- *Convert to mp3* (`ACTIONS["convert"]`, `job_convert`): offline, one or many songs. Asks first: encoded a second time, and how to get
  back. As good as a download as mp3: both are made from the same stream.
- *Restore opus file*: the Undo of the conversion, where you look for it. Only for songs whose old file is kept: your imports and those whose video is gone, 30 days
  ([storage.md](storage.md#a-undo-without-the-kept-file-historypy)). With a working video the old file isn't kept: *Re-download as opus*.
- *Re-download as …* is `job_download(again=True)`, greyed out with the reason without a working video. When the file's
  sound isn't from the song's video (`AudioFile.source_id` empty or another source), the confirmation says that the sound may change.
- Prepare copies the file into staging: ffmpeg never holds the library's file open, so tags and renames meanwhile aren't blocked.
  Finish checks that the song still has the same `AudioFile` (source, format).
- Entry, names, cover, sources and playlists stay. `fingerprint` is emptied, as after a download.

### F. Normalizing
Songs are brought to about -14 LUFS, the level streaming services use.

| Type | How | Depends on the player | Undo |
|---|---|---|---|
| mp3 | the gain value in every frame | no: every decoder needs it for the sound | exact, at any time |
| opus | the gain value in the header (`OpusHead`, "output gain") | a little: RFC 7845 says players SHOULD apply it by default | exact, at any time |

**mp3** (`metadata/mp3_gain.py`, new): an mp3 is a row of short frames, each with a gain value the decoder multiplies by. Adding the same
number to all of them makes the song louder or quieter. One step is 1.5 dB, so a song ends at most 0.75 dB from the target, which is hardly heard.
- Not ffmpeg's `loudnorm` / `volume`: they would encode the existing mp3s a second time. `loudnorm` may also flatten the
  difference between quiet and loud parts of a song; this never does.
- Mono and stereo, MPEG 1 and 2, variable bitrate; the Xing / LAME frame at the start is skipped. A file with a checksum per frame (rare)
  gets it recalculated. If a value would leave 0-255, fewer steps are taken for the whole song: only then is it reversible.
  A file the parser doesn't understand all through stays as it is (in the job's message; no label).

**opus** (`metadata/opus_gain.py`, new): one value, steps of 1/256 dB; the page's checksum is written anew. Tried
2027-01-01 on a real file with ffmpeg: -10 dB in the header, measured -13.0 → -23.0 LUFS; taken back, the same bytes.

**Your players** (looked up 2027-01-01)
- **MusicBee** (3.7.1 here) plays opus with BASSOPUS, which applies the header's gain. MusicBee puts its own volume analysis there too: don't run it on the library.
  Nothing found about an extra 5 dB. A 3.5 build ignored the header for a while; fixed.
- **Poweramp:** its developer says that the header's gain is always applied, tags or not. It adds 5 dB (a setting of its own) when a volume tag is present, because the
  opus tag aims 5 dB lower than ReplayGain. So LibSync writes no tag. (Read as search excerpts: the forum refuses programs.)
- **Try before building:** one song as mp3 and as opus, both normalized to the same loudness, in both players, ReplayGain on and off: equally loud.

**Volume tags in a file** (an import, `REPLAYGAIN_*` and `R128_*`, ID3 `RVA2`) are wrong once it is normalized, and a player would add them: taken out, kept in `LIBSYNC`, and
written back when the normalizing is taken back.

**Quiet songs** are turned up only until their peak reaches -1 dB (6 of the 8 stop there, still a little quiet), and by 12 dB at most (a
nearly silent recording would only become loud noise).

**Measure first, always.** ffmpeg's `ebur128` gives loudness and true peak. It answers "does it need it?", and a song that
fits is left alone, so running it twice changes nothing.
- A conversion measures on the way (one ffmpeg run); then the steps are applied in staging, before the file is in the library.
- Files without a conversion (today's library, imported mp3s, opus): `job_volume` in the audio lane, 4 at once, about a minute
  for 187 songs. Prepare copies the file to staging, work measures it, finish writes the gain through `safe_files`.

**Remembered** in the file's `LIBSYNC` tag and in `AudioFile.gain`: what was changed (0: measured, it fits; none: never looked at).
- An import without it counts as not normalized: it is measured.
- An import with it is measured too (0.9 s): the mark says what can be taken back, not that the file is still right (another
  program may have changed it).
- `gain` belongs in `history.FILE_COLUMNS`: an Undo that brings an old file back brings its value too. A new file starts without one.

**When:** by itself after every download, conversion and import. Setting *Normalize* (library setting): on for a new library; in yours it is off until you turn it on. That asks, then starts `job_volume` for every song without `gain`. Turning it off offers to take it
back. Never at app start. No History entry per song: like a renamed file, it follows a setting and is taken back there.

### G. Fingerprints (`duplicates.check_sound`)
Built: [duplicates.md](../duplicates.md).

## Steps
Each one leaves the app working, with its tests and docs, and is its own commit.

| # | What | Size | Needs |
|---|---|---|---|
| 1 | A: hourly limit. **Built 2027-01-01**: [apis.md](../apis.md#youtubes-hourly-limit) | small | |
| 2 | B: audio lane. **Built 2027-01-01**: [jobs.md](../jobs.md) | medium | |
| 3 | C + D: work beside the job, downloads. **Built 2027-01-01**: [jobs.md](../jobs.md#work-beside-the-job), [files.md](../files.md#audio-files) | large; the core | 1 |
| 4 | G: fingerprints. **Built 2027-01-01**: [duplicates.md](../duplicates.md) | small | 3 |
| 5 | [storage.md](storage.md): cleaning up, Undo without the kept file, sizes in Settings | medium | |
| 6 | E: mp3 and opus only, imports of other types, the label, *Convert to mp3*, *Restore* | large | 3, 5 |
| 7 | F: normalizing mp3 | medium | 3 |
| 8 | F: normalizing opus | small | 7; the try in MusicBee and Poweramp |

For F, `download.convert` has to return loudness and peak too (today: the file's path).

## Tests
Without network and without real conversions: `procs` replaced by a fake program that can be held, fail or write a file.
- **E:** every cell of the tables, with the names and cover that were in the file; the warning only when something is converted; a library set to m4a; an mp3 is never
  converted to opus; *Restore* only while the old file is there.
- **F:** small real mp3s in `tests/` (mono, stereo, MPEG 2, with checksum): the right frames change, taking back gives the same bytes, a
  damaged file stays as it is; quiet songs stop at the peak; a second run changes nothing; an import with and without the mark; Undo
  of a *Re-download*. opus: ffmpeg measures the new loudness, taken back the bytes are the same; volume
  tags go and come back.
- **By hand, once:** a bulk download beside a bulk search, with the page open.

## Docs to change with it
[jobs.md](../jobs.md) (lanes, work beside the job, stopping) · [apis.md](../apis.md) (hourly limit) ·
[outages.md](../outages.md) (two jobs asking) · [files.md](../files.md) (types, normalizing, the `LIBSYNC` mark) · [states.md](../states.md) (the labels) · [sync.md](../sync.md) (imports) ·
[actions.md](../actions.md) (*Convert to mp3*) · [ui.md](../ui.md) (filter) · [history.md](../history.md) (kept files) ·
[vocabulary.md](../vocabulary.md): rows for **Format** and **normalize** first.

## Later (not part of this)
Removing silence and intros: [open.md](open.md#files). They need the parts above, and loudness should be measured after a cut.

## Left open
- The try in MusicBee and Poweramp (F), before step 8.
