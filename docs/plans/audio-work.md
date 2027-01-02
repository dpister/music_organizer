# Audio work: faster downloads, file types, normalizing (steps 1 to 7 built)

Written 2027-01-01. Takes over *Multithreaded jobs*, *Conversion in the app* and *Volume normalisation* from
[open.md](open.md). One set of parts for everything that runs ffmpeg or fpcalc over many songs, built in
[steps](#steps) that each work on their own.

## Decided
- The library holds **mp3 and opus**, nothing else. The setting *Preferred file type* is one of them; no m4a any more.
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
Built: [jobs.md](../jobs.md), [outages.md](../outages.md#the-outage-window).

### C. Work beside the job (`services/beside.py`)
Built: [jobs.md](../jobs.md#work-beside-the-job).

### D. Downloads (`sources/download.py`, `app.job_download`)
Built: [files.md](../files.md#audio-files).

### E. File types and conversion
Built: [files.md](../files.md#file-types), [states.md](../states.md#audio-file), [actions.md](../actions.md#audio-file), [sync.md](../sync.md#importing-files).

### F. Normalizing
mp3 is built: [files.md](../files.md#normalizing). Built differently from the first plan: a new file is measured once it is finished (not during the conversion, about 1 s beside the job), and volume
tags are taken out for good, not kept to be written back.

**opus** (`metadata/opus_gain.py`, new): one gain value in the header (`OpusHead`, "output gain"), steps of 1/256 dB; the page's checksum is written anew. It depends a little on
the player: RFC 7845 says players SHOULD apply it by default. Tried 2027-01-01 on a real file with ffmpeg: -10 dB in the header, measured -13.0 → -23.0 LUFS; taken back, the same bytes.
The rest is as for mp3: `normalize.staged`, `due` and `changed` take opus files too, `R128_*` tags are taken out.

**Your players** (looked up 2027-01-01)
- **MusicBee** (3.7.1 here) plays opus with BASSOPUS, which applies the header's gain. MusicBee puts its own volume analysis there too: don't run it on the library.
  Nothing found about an extra 5 dB. A 3.5 build ignored the header for a while; fixed.
- **Poweramp:** its developer says that the header's gain is always applied, tags or not. It adds 5 dB (a setting of its own) when a volume tag is present, because the
  opus tag aims 5 dB lower than ReplayGain. So LibSync writes no tag. (Read as search excerpts: the forum refuses programs.)
- **Try before building:** one song as mp3 and as opus, both normalized to the same loudness, in both players, ReplayGain on and off: equally loud.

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
| 5 | [storage.md](storage.md): cleaning up, Undo without the kept file, sizes in Settings. **Built 2027-01-01** | medium | |
| 6 | E: mp3 and opus only, imports of other types, the label, *Convert to mp3*, *Restore*. **Built 2027-01-01** | large | 3, 5 |
| 7 | F: normalizing mp3. **Built 2027-01-02**: [files.md](../files.md#normalizing) | medium | 3 |
| 8 | F: normalizing opus | small | 7; the try in MusicBee and Poweramp |

## Tests
Without network and without real conversions: `procs` replaced by a fake program that can be held, fail or write a file.
- **F, opus:** ffmpeg measures the new loudness, taken back the bytes are the same.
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
