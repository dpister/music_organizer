# Audio files, tags and playlists

Each song is stored once (`AudioFile.path`, relative to the library root). Playlists are published as `.m3u` files and
a tag. Code: `metadata/tagger.py`, `services/library.py` (`sync_track_file`), `services/file_info.py`,
`sources/download.py`, `export/playlists.py`.

## Audio files
- The library keeps [mp3 and opus](#file-types).
- A download has three stages (`sources/download.py`): `fetch_song` (yt-dlp gets YouTube's stream, and the thumbnail) → `convert` (ffmpeg, in
  `local_dir()\staging`) → `file_song` (into the library). `job_download` downloads the next song while one is converted
  ([jobs.md](jobs.md#work-beside-the-job)): 3.6 s per song instead of 6.2 (10 songs without Deno, 2027-01-01), the same files. With Deno
  about 8 s: yt-dlp then uses addresses YouTube only opens 4-6 s later, and waits for that.
- A song that got another video or a file during the conversion is skipped (`Overtaken`), the job's message says so; one deleted meanwhile is left out.
- A running download or conversion stops at once on ✕ Stop.
- ffmpeg is required for downloads ([data-locations.md](data-locations.md#programs)).

## File types
`services/file_types.py`. The library keeps **mp3** and **opus** (`config.AUDIO_FORMATS`); the setting *Preferred file type* (`Config.audio_format`) is the one
LibSync makes. A library set to m4a (a former third type) is read as opus.

| From | mp3 | opus |
|---|---|---|
| A download | encoded, V0 (`libmp3lame -q:a 0`) | YouTube's opus stream, copied. None there: the best other one, encoded; the song's History says so |
| An imported mp3 or opus file | stays | stays |
| Any other import (`tagger.AUDIO_EXTENSIONS`) | encoded, V0 | encoded, 160 kbps |
| An opus (or old m4a) file of a song | *Convert to mp3* | m4a: *Convert to opus* |
| An mp3 file of a song | | never converted: *Re-download as opus*, or *Restore opus file* |

- Encoding keeps at most two channels (`_TWO`) and no tags; the tags are written anew.
- **Changing the setting converts nothing.** Songs with the other type get the label [Format](states.md#audio-file), which is also a filter.
- **A file that is replaced by its conversion** (`file_types.convert`) must be as long as it was (`SHORTER`): of a damaged file ffmpeg gives the readable
  start and says that all is well. Refused, the old file stays. Not for `.aac`, whose length is a guess.
- **Conversions in an import:** `file_types.conversions`, made ahead beside the job ([jobs.md](jobs.md#work-beside-the-job)), in `staging\import`.

## Normalizing
`services/normalize.py`, `metadata/mp3_gain.py`, `metadata/opus_gain.py`. With the setting *Normalize songs automatically* (`Config.normalize`) songs are brought to `TARGET` = -14 LUFS (how loud a whole song
sounds). On in a library LibSync starts (`config.start_library`), off in an older one.
- **mp3:** every frame has gain values the decoder multiplies by. The same number of steps (1.5 dB each) is added to all of them: nothing is encoded
  again, and subtracted the sound is the same byte for byte. Fewer steps if a value would leave 0-255. Checksums are written anew.
- **opus:** the header (`OpusHead`) has one gain value, in 1/256 dB, so a song ends exactly on the target. It depends on the player: RFC 7845 says it should always be
  applied. **With it goes the volume tag** `R128_TRACK_GAIN` / `R128_ALBUM_GAIN` = `tagger.R128` (-5 dB), in every opus file that was looked at, as long as it is normalized:
  MusicBee 3.7.1 ignores the header without a volume tag, and adds 5 dB to what the tag says; so does Poweramp. Together: 0. Tried by ear 2027-01-02 in both, equal to a
  normalized mp3. MusicBee needs ReplayGain turned on for it. A player that reads the tag without adding 5 dB plays opus 5 dB too quiet. [What was tried](#opus-in-the-players).
- **Why not otherwise:** ffmpeg's `loudnorm` / `volume` would encode the sound again. An mp3 gets no volume tag: a player may ignore it, or add something of its own.
- **Measured first** (`measure`: ffmpeg's `ebur128`). Within `CLOSE_ENOUGH` = 1 dB a song stays as it is, so a second run changes nothing. A quiet song is turned
  up only until its peak is at -1 dB, and by 12 dB at most; silence stays.
- **Not understood** (an mp3 from the first frame to the last; an opus file with a wrong checksum or several parts): the file stays as it is, the job names it, `AudioFile.gain_state` says why; not tried again until the song has
  another file. ffmpeg couldn't measure it: tried again with the next songs.
- **Remembered in the file** (`gain` in its `LIBSYNC` tag, in dB) and in `AudioFile.gain`. Every file that becomes a song's brings its own value (`file_info.take_gain`:
  download, conversion, Undo, import), and the file is believed rather than the database. An imported file is measured even with the mark.
- **Volume tags** of other programs (ReplayGain, mp3gain, `RVA2`, `RVAD`, `RGAD`) are taken out of a normalized file (`tagger.remove_volume_tags`, `write_tags`): they are wrong then, and a
  player would add them.
- **When:** downloads and conversions in staging, before the file is in the library (`staged`). The others by `app.job_normalize`, for every song without `gain_state`:
  turning the setting on, and `request_normalize` after an import, download, conversion or Undo. Not at app start. After ✕ Stop, Settings offers the rest.
- **Turned off,** it asks whether to take it back too (`job_normalize_back`).
- No label and no History entry: like a file's name it follows a setting.
- Before (187 songs, 2027-01-01): 171 too loud, most near -7 LUFS, 8 fit, 8 too quiet; 157 peaked above 0 dB, where a player may cut the tops off.

### Opus in the players
Tried by ear 2027-01-02: the same minute of a song, compared with the normalized mp3 (the 5 dB are concluded from it).

| File | MusicBee 3.7.1, ReplayGain on | Poweramp |
|---|---|---|
| header gain only | header ignored | equal |
| header gain + `R128_TRACK_GAIN` 0 | louder (5 dB) | louder (5 dB) |
| `REPLAYGAIN_TRACK_GAIN` only | louder (5 dB) | equal with ReplayGain on |
| `R128_TRACK_GAIN` only | louder (5 dB) | louder (5 dB) |
| **header gain + `R128_TRACK_GAIN` -5 dB** | **equal** | **equal** |

MusicBee's decoder (BASSOPUS) applies the header by itself, MusicBee turns that off. Its volume analysis may write into the header: don't run it on the library.

## Power cuts
Songs, covers and `settings.json` are changed through `safe_files.py`: a copy beside the file (`.libsync-tmp-…`) is written,
forced to the disk (`fsync`) and swapped in, so a power cut leaves the old or the new file.
- A song or cover that can't be swapped (another program has it open) is written directly.
- Tags that are right already are not written again (`tagger.write_tags`).
- A copy left behind is deleted by the next library folder check, once it is an hour old.

## All or nothing
Files that change together move inside `safe_files.all_or_nothing()` with the database's commit: an exception takes every `safe_files.move` back
and runs the `on_failure` steps; the caller rolls the session back. Used by Undo (`app.undo_now`), a download (`file_song`) and a rename with its tags (`sync_track_file`).
- A file that is being played can't be renamed: nothing changes, `download.IN_USE` says why. An Undo in a job looks before it downloads or changes YouTube
  (`safe_files.in_use`).
- Not covered: a power cut between two moves. The old file is then in `local_dir()\history\files`.

## File names and folders
Templates in the library's `settings.json` (`Config`), rendered by `tagger.render_relative_path`:
- `folder_template` (default `{category}/{group}`; "" = all in the library root; not on the Settings page).
- `filename_template` (default `{main_artist} - {title}{variant_suffix}`) and per category `filename_templates`
  (default Game: `{series|main_artist} - {title}{variant_suffix}`).
- Placeholders: `title`, `artist`, `main_artist` (artist without a remixer the title names), `theme` (Info), `series`,
  `group` (series, else artist), `category`, `variant`, `variant_suffix`, `year`. `{a|b}` = first non-empty. Empty
  brackets, dangling dashes and double spaces are tidied away.
- Each component is made safe for Windows and Android (illegal characters → `_`, reserved names, ≤ 100 characters).
  Two songs with one name: the second gets " [<track id>]". A file LibSync doesn't know is never overwritten.
- `sync_track_file` renames and retags after every change of a field, the cover or a playlist; empty folders left
  behind are removed. Many songs at once: `app.job_sync_files`.

## What is written into a file
- Ordinary tags: title, artist, series (album), category (genre), year, version, playlists (`PLAYLISTS` / Grouping,
  joined by "; "), cover.
- The link: `SOURCE_ID` (`youtube:<id>`) and the address in the comment: the song's video.
- `LIBSYNC` (JSON, `services/file_info.py`): the source the sound came from (if not the song's video); what [normalizing](#normalizing) changed; the song's
  sources with title, channel, length, state (original, replacements, merged; not suggestions or wrong ones); Info,
  hints, locks, automatic values, approvals, open fields, database entry, rejected entries, whose cover it is. A new `Track` column you set or the app
  concludes belongs in `file_info.KEPT`.
- Written with every tag change; what changes without one (a lock) at the next library folder check, and before
  *Delete Song* with *Keep the file*.
- Re-imported, such a file is the song it was, without a new search. If the library has the song, the database wins
  (only unknown sources are added). A file with only a link is taken as right: the sound came from that video.

## Playlists (`export/playlists.py`)
- One `.m3u` per playlist (UTF-8, `#EXTM3U`, paths relative to the playlist folder `Config.playlist_dir`, default the
  library root), with `#EXTINF` length and "Artist - Title". Songs without a file are left out.
- The second line is `playlists.M3U_MARKER`: only files with it are ever deleted (renamed or removed playlists, `.m3u8`
  of older versions).
- The playlist tag is rewritten only in files whose playlists changed.
- Recommended players: Musicolet, Poweramp (Android), MusicBee, foobar2000 (PC).

## Covers
`<library>\.libsync\covers\<song id>.jpg`: 1000 × 1000 JPEG (`metadata/covers.py`). An automatic cover carries a JPEG comment
that says where it is from (`cover_origin`: the entry's or the thumbnail's address). Replaced by another cover it is kept
in `covers\kept\` (one of each kind per song), and *Automatic Cover* or a removed entry takes it from there. A cover saved
before 2026-12-30 has no comment: loaded once more. Thumbnails of found sources: [sources.md](sources.md#the-source-window-_pickerhtml-apppicker_).
