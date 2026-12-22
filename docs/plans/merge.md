# Merging two songs: how it works now, and a plan (not built)

Written 2026-12-22. Nothing here is built yet. The merge as it is today: [duplicates.md](../duplicates.md#merge-into-this-song-duplicatesmerge).

## 1. What a merge does today
*Merge into this song* (`app.merge_songs` → `duplicates.merge`) keeps the song whose page you are on ("kept") and
deletes the other one. Your assumption is right: the kept song is taken as the truth, and the other's information is
dropped. There are three exceptions: the video, the file, and the playlists.

| Part | What happens |
|---|---|
| Names (title, artist, series, Info, variant, year) | The kept song's. The other's are dropped; its titles become alternative names of the kept song (`aliases.move_song`). |
| Hints, locks, approvals | The kept song's. The other's are dropped. |
| Database entry, wrong entries, Data state | The kept song's. The other's entry and its "wrong" marks are dropped. |
| Cover | The kept song's, even when it has none and the other has one. |
| Video | The kept song's. **Exception:** a kept song with no video at all (imported from a file) takes the other's video. |
| Uploads | All of the other's uploads move under the kept song's Sources (origin "merge"). Suggestions are dropped, wrong marks stay. |
| File | The kept song's. **Exception:** it takes the other's file if it has none, or with *Use the other song's file*. The unused file goes to the Recycle Bin. |
| Playlists (LibSync) | **Exception:** the kept song joins every playlist the other was in and it wasn't, at the other's position. |
| YouTube playlists | Only with *Also remove the other video from the YouTube playlist that has both*: offered only when both videos are in the same YouTube playlist. Nothing else changes on YouTube. |
| History | The other's History is deleted. The kept song gets one entry, "Merge into this song", with no Undo. |

## 2. What goes wrong today (tested 2026-12-21)
1. **Different YouTube playlists** (kept in P1, other in P2). Nothing changes on YouTube, and the YouTube box isn't
   offered at all. In LibSync the kept song joins P2, so it shows *Not in playlist: P2*. The Import page lists the
   other video as "replaced", which describes a replacement, not a merge.
2. **Both in P1, merged only in LibSync.** The duplicate stays in the YouTube playlist. The song shows nothing wrong
   (one of its videos is there), and the Import page again says "replaced".
3. **The other song is only in a LibSync playlist.** The kept song joins it. Fine.
4. **The kept song's video is dead, the other's is alive.** The kept song stays "Video gone", although the live
   upload is now one of its uploads. You have to switch to it by hand.
5. **The kept song has no video (imported from a file).** It takes the other's video, so its names now start from that
   video. `docs/duplicates.md` says the kept song keeps its names, and the next search uses the other video's title.
6. **You had taken the kept song out of P1 in LibSync only, and the other song is in P1.** The merge puts the kept
   song back into P1 through the other's place. Under the rule you want ("in all playlists both songs were in"), that
   is correct. The Import page's "removed" note for P1 disappears with it.
7. The other song's cover is never used, even when the kept song has none.
8. The other song's History is deleted.

## 3. Which direction: "the more complete song stays"
A song is judged on the five parts of its State ([states.md](../states.md)) and on your own work on it:

| Part | Complete when |
|---|---|
| Video | it has one and it plays (not gone, blocked or members only; 18+ counts) |
| Database | matched, or approved without DB entry |
| Data | confident, or approved |
| Cover | it has one |
| File | it has one |

Rules, in this order. Each gives a **preferred direction** (the main button, *Merge into this song* on the page of
the song that should stay) or none. The other way is always possible through **Merge anyway** (decided 2026-12-22):
1. **One song is at least as complete in every part, and more complete in some part.** It is preferred. On the other
   song's page the main button is greyed out and says why ("The other song is more complete: it has a database entry
   and a file"); *Merge anyway* is next to it.
2. **Each song has a part the other lacks** (one has the file, the other the database entry). No direction is
   preferred. The page says what to fix first ("Search Databases for this one, or download the other one's file"),
   which is your "fix one, then merge"; *Merge anyway* works in both directions.
3. **Both are complete, and their data are the same** (title, artist, series, Info, variant, year, entry). The
   **older song** (lower id) is preferred. That is usually the one whose file has no " [id]", see below. Keeping the
   newer one is possible too (decided 2026-12-22): on its page the main button says *Merge into this song (the newer
   one)*. There is nothing to lose, so no warning.
4. **Both are complete, but their data differ.** Both directions are offered as main buttons, and the confirmation
   lists what differs ("Title: Gurenge / Gurenge (TV Size)", "DB entry: Deezer 123 / iTunes 456"), so you can choose.

**Merge anyway** asks first, in the app's confirmation window. The window lists what the kept song lacks and the
other song has, and what is lost: "The other song's database entry (Deezer: Gurenge · LiSA) and its file are lost;
this song keeps its own". The button is red. The merge itself is the same as any other, with the same YouTube box.
Where the kept song lacks a part, it takes it from the other where it can, as sections 4 and 5 describe: the video as
a replacement, the cover, the file. The database entry and the Data are never taken: the next search finds them.

Hints and locks: a song with your hints or locks counts as more complete in its Data. Your work is never dropped
without you seeing it. Rule 4 covers the case where both songs carry some.

**The " [id]" in a file name.** Yes: when two songs would get the same file name, the second one gets " [<song id>]"
appended (`tagger.unique_relative_path`). It isn't stored on the song; it only shows which song took the name second.
So "the one with the [id] is eaten" usually means "the newer one goes", which is rule 3. After the merge, the
other's file goes to the Recycle Bin and the name is free. The kept song then gets the plain name at its next rename,
even if it was the one with " [id]".

## 4. Playlists after a merge
**In LibSync:** the kept song is in every playlist either song was in.
- Where both were, it keeps its own position. Where only the other was, it takes the other's position.
- Case 6 is then intended. The confirmation says it: "It is added to P1 again (you had taken it out)".

**On YouTube** (new box, "Also on YouTube: the kept song's video in every YouTube playlist either song is in"):
- It is always shown, and greyed out without a working sign-in or for a playlist of another channel (`yt.for_playlist`).
- Unticked by default, like the other YouTube boxes.
- What it does, for each YouTube playlist:
  - **Has the other's video only:** the kept song's video takes its place, like *Replace song on Youtube*: inserted at
    the same position, then the old one removed (`untracked.replace_on_youtube` logic).
  - **Has both:** the other's video is removed. This is today's box.
  - **Has the kept song's video only:** nothing.
- Each step goes into the merge's History entry (`history.youtube_step`).
- Unticked: the song shows *Not in playlist* where its video is missing (as now). The Import page says "merged into
  “X”" instead of "replaced" (cases 1 and 2).

## 5. Video, cover and file
- **Video:** the kept song's. If it is dead and the other's plays (case 4), the other's becomes its replacement, as
  *Replace song locally* would: the audio and the playlist slots come from it, the names stay. With the direction
  rules, case 4 only happens when the kept song is better everywhere else.
- **A kept song without any video** (case 5): it is less complete in its Video, so rule 1 keeps the other song. If you
  still merge that way (rule 4), the other's video becomes a replacement, not the song's own video: its names stay.
- **Cover:** the kept song's. If it has none, the other's cover is taken (case 7).
- **File:** as now (kept, unless it has none or you tick *Use the other song's file*).

## 6. History
- The other song's entries move to the kept song (`ChangeLog.track_id`, `Action.track_id`).
- On the kept song's page they are shown folded under the merge entry, as "From the merged song “X”". They have no
  Undo: they describe a song that doesn't exist any more.
- The merge entry itself lists what it did: the uploads moved, playlists joined, file and cover taken, and YouTube
  steps. It still has no Undo (decided 2026-12-21).

## 7. Edge cases to test
- A job works on either song: refused, as now.
- One song is approved without DB entry and the other is matched: matched counts as more complete (rule 1).
- Different variants (only the *sound* sign can pair those): always rule 4, and the confirmation names the variants.
- Both have files: the *Use the other song's file* box, as now.
- A playlist that has both songs: one entry, at the kept song's position.
- A YouTube playlist of another channel: its YouTube step is greyed out; the other playlists still work.
- The other's video is already gone from YouTube: it is removed from the playlist, and the kept song's video inserted.
- The kept song's dead video is in a YouTube playlist, and the other's live one is the replacement: the same as
  *Replace song on Youtube* after the merge.
- Both songs are in no playlist; only one has a file; neither has a video.
- A merge while the History of either song has an Undo in progress (a YouTube undo job): refused.

## 8. Order of work
1. Completeness and direction (`duplicates.completeness`, `duplicates.direction`), the buttons on the song page
   (main button, greyed with its reason, *Merge anyway* with its list of what is lost). Tests for rules 1–4.
2. Playlists in LibSync with positions, and the case-6 note in the confirmation.
3. The YouTube box: plan the steps (pure function, tested), then `job_change_youtube` with steps recorded.
4. Video replacement (case 4), the cover (case 7), and the Import page wording (cases 1 and 2).
5. History: move the entries, show them folded.
6. Update docs/duplicates.md and docs/history.md.

## Decided (2026-12-22)
- **Merge anyway** exists, for rules 1 and 2. It says what is lost.
- **Keeping the newer song** (rule 3) is possible, as a normal button without a warning.
