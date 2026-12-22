# The same song twice

**Certain:** the same video is one song (enforced by the database). Everything else is only pointed out; nothing is
joined or deleted on its own. Code: `services/duplicates.py`; pass `duplicates.find(session)` to `track_view` in loops.

## Possible duplicates
Each sign is enough on its own:
- **Sound:** stored fingerprints of the files compared (first two minutes, ≥ 90 %, any shift, so a longer intro doesn't
  matter). Measured on 183 songs: two uploads of one song 92 %, the most alike other pair 57 %. TV size, live or sped-up
  versions don't sound the same.
- **Entry:** both matched (not Unsure) to the same database entry, same variant.
- **Names:** same title and variant and an artist in common (any script, `romaji.fold`). The title alone says nothing
  ("Again" by YUI and by Masaru Yokoyama).

Names and entries are compared whenever songs are shown. The sound is compared in the background
(`app.check_duplicates`) at app start, when the Import page opens, after downloads and imports; a file without a
fingerprint is listened to first (needs fpcalc, not an AcoustID key). All local: nothing is sent.

Shown as *Possible duplicate* under the title, tab *Duplicates?*, and on the song page with the reasons, both videos and
both files. Not part of *Needs fixing*. **Not a duplicate** hides it on both songs for good (`DuplicatePair.different`);
*Might be a duplicate* takes that back.

## Merge into this song (`duplicates.merge`)
The song whose page you are on stays, with its names, cover, video and file.
- The other's uploads go under its Sources ("from a merged song"): known, never imported again as new songs. Wrong marks
  stay; suggestions are dropped. Names never come from a merged upload.
- It joins the other's playlists at that song's place.
- It takes the other's video or file only if it has none, or the file with *Use the other song's file*. The unused file
  goes to the Recycle Bin.
- *Also remove the other video from the YouTube playlist that has both* (unticked, needs sign-in); otherwise the Import
  page lists it as "this song has another video now".
- The other's names, hints, history and cover are lost; its titles become alternative names of the kept song. History
  entry "Merge into this song", **no Undo**. Refused while a job works on either song.

## Before an import
"Maybe you already have it" (a library song with the same title, variant and an artist in common) and "Looks like the
same song as … in this list" (two new entries alike: two uploads, or a file naming another video). Importing makes a
second song. ([sync.md](sync.md#the-list))
