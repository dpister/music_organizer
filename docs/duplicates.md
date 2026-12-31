# The same song twice

**Certain:** the same video is one song (enforced by the database). Everything else is only pointed out; nothing is
joined or deleted on its own. Code: `services/duplicates.py`; the rows of many songs (`app.track_views`) ask it once.

## Possible duplicates
Each sign is enough on its own:
- **Sound:** stored fingerprints of the files compared (first two minutes, ≥ 90 %, any shift, so a longer intro doesn't
  matter). Measured on 183 songs: two sources of one song 92 %, the most alike other pair 57 %. TV size, live or sped-up
  versions don't sound the same.
- **Entry:** both matched (not Unsure DB) to the same database entry, same version.
- **Names:** same title and version and an artist in common (any script, `romaji.fold`; `duplicates.Names`, also used
  before an import). The title alone says nothing
  ("Again" by YUI and by Masaru Yokoyama).

Names and entries are compared whenever songs are shown. The sound is compared in the background
(`app.check_duplicates`) at app start, when the Import page opens, after downloads and imports; a file without a
fingerprint is listened to first (needs fpcalc, not an AcoustID key). All local: nothing is sent.

Shown as *Possible duplicate* under the title, tab *Duplicates?*, and on the song page with the reasons, both videos and
both files. Under *Unresolved state*. **Not a duplicate** hides it on both songs for good (`DuplicatePair.different`);
*Might be a duplicate* takes that back.

## Merging two songs (`duplicates.merge`)
One song stays ("kept"), the other is deleted. The kept song is the truth: its names, hints, locks, database entry
and Data stay. Route `app.merge_songs` (`/tracks/<kept>/merge/<other>`), table `app.merge_view` / `app.dup_details`,
confirmations `app._merge_ask`. Refused while a job works on either song (also an Undo on YouTube). **No Undo.**

### The table (song page, *Possible duplicates*)
Rows *This song*, *Duplicate 1*, *Duplicate 2*… (`r["duplicates"]` order), each with a small cover and its data as
"label: value" (`app.dup_details`, "none" when empty): title, artist, series, Info, year, version, video (its title,
"(gone)"), DB entry (`duplicates.entry_state`), your hints and locks and the number of History entries (when there
are some). Then its playlists and its file in a player that shows the file's length at once (`preload="metadata"`; no
length column: the video's is [rounded](sources.md#the-length)).
Values that differ between this song and a duplicate are bold on both rows (`duplicates.differs`). A yellow note lists the song's issues
(`duplicates.issues`): no video / video gone, no DB entry (an approval without one counts as one), unconfirmed Data,
no cover (*No Cover* chosen counts as one), no file. Which way to merge is yours: songs with issues should go into
songs without.

Buttons (plain, the second line says which song stays):
- on a duplicate's row: *Merge this Song into Duplicate N* (keep Duplicate N), and *Not a duplicate*
- on *This song*: *Merge Duplicate N into this Song* (keep this song); with several duplicates, a list picks N
  (`#mergepick`)

The confirmation: "Duplicate 1 becomes part of this song. This song stays in the playlists of both songs. There is no
undo.", the tick boxes, then a table of what changes (`confirm_attrs(changes=…)`, drawn by `showChanges` in
base.html): one row per name or entry that differs, the video and cover if taken, the file, sources, playlists, the
other's hints and locks and History; sources by their video titles, one bulleted entry each (a list value); columns the two songs, → , after. The *After* of the file follows *Use the file
of …*.

### What the kept song gets
- **Sources:** all of the other's under its Sources ("from a merged song", origin `merge`): known, never imported again.
  Wrong marks stay; suggestions are dropped. Names never come from a merged source.
- **Video** (`duplicates.taken_parts`): its own. If it doesn't play and the other's does, or it has none (a song from a
  file), the other's becomes a **replacement** (`videos.use_source`, `replacement`): audio and playlist slots, the names
  stay. A song from a file then keeps naming itself from its file tags (`naming.video_detection`).
- **DB entry:** its own; with none (approved without one counts as none), the other's, unless you marked it wrong on
  this song (`_take_entry`). The names stay; the Data is judged again against this song's video (`matching.judge_data`).
- **Cover:** its own; with none (and *No Cover* not chosen), a copy of the other's.
- **Audio file:** its own; the other's if it has none, or with *Use the file of …*. The unused one goes to the Recycle Bin.
- **Playlists:** every playlist either song was in: its own place where both were, the other's place elsewhere. Also one
  you had taken the kept song out of: the table's *Playlists* row shows it.
- **Names:** its own. One it has none of (artist, series, Info, year: `duplicates.filled_names`) comes from the other
  as a hint (`edits.set_field`), locked where the other had it locked, so the next check keeps it; one you locked
  empty stays empty. The other's titles become alternative names (`aliases.move_song`).
- **History:** one entry *Merge into this Song* (`history.action`, key `dup_merge`) with what changed (sources,
  playlists, video, DB entry, file, cover) and a `merge` row. The other song's entries move to the kept song, folded under it
  ([history.md](history.md#merged-songs)).

### YouTube (*Also on YouTube…*, `youtube=true`)
Always shown, unticked, greyed out without a working sign-in or when there is nothing to change. Planned from how the songs are when the job runs
(`app.merge_youtube` → `duplicates.youtube_plan`, a pure function), done by `app.job_merge` before the songs are merged ([order](youtube-account.md#order-youtube-first-then-libsync); if YouTube refuses, both songs stay), per YouTube playlist
whose LibSync playlist has the kept song:
| The YouTube playlist has | Change |
|---|---|
| the other's video only | the kept song's video inserted at its place, then the other's removed |
| both | the other's removed |
| the kept song's only | nothing |
The kept song's own video takes part too when the merge gave it a replacement (its dead one is swapped like *Replace Video
on YouTube*). If the kept song's video can't go in (gone, not YouTube), the old one stays. Playlists of another channel
are left out (named in the box). Each step is a YouTube row of the merge entry (`history.youtube_step`).
Unticked: the song shows *Not in playlist* where its video is missing; the Import page lists the other video as
"its song was merged into …" (`Item.what == "merged"`), not as a new song.

## Before an import
"Maybe you already have it" (a library song with the same [names](#possible-duplicates)) and "Looks like the
same song as … in this list" (two new entries alike: two sources, or a file naming another video). Importing makes a
second song. ([sync.md](sync.md#the-list))
