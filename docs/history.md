# History and Undo

Code: `services/history.py` (entries, Undo), `app.undo` / `app.undo_entry` / `app.job_undo` (routes and the
YouTube part), the History table in `templates/track.html`.

## One entry per action
Every action on a song runs inside `history.action(session, track, key)`. The song's state is read before and after
(`history.snapshot`); what differs is saved as the entry's rows. Nothing changed: no entry. The caller commits.

```python
with history.action(session, track, "db_wrong"):
    reject_entry(session, track)
```

- `key`: an `app.ACTIONS` key (the entry is named like the button) or one of `history.LABELS` (Edit, Reset field,
  Look up with the new video, Add to / Remove from playlist, Playlist category, Format clean-up, Names page, Import...).
- An action inside another action of the same song is part of it. `set_field` outside of any action makes an entry of
  its own (`history.field_written`: anime names that spread to other songs of the anime).
- `origin`: `you`, or `auto` ("by LibSync": the first search after an import, the format clean-up).
- `batch`: the same for every song of one bulk action; the entry then offers *Undo for all N*.
- A song searched twice by one job, or again by its [follow-up](outages.md#follow-up), has one entry (`join`), if that is still its newest (`history.last_entry`).
- `join`: a job that finishes what a button started goes on with the button's entry. *Replace source link locally* /
  *Add source link* and the lookup after it (`job_after_pick`: search, cover, file) are one entry. The job is
  submitted once the button's entry is saved (`history.after_commit`).
- `merge_within`: typing a playlist's default category makes one entry per song, not one per key.

### The parts of a song's state (`history.snapshot`)
| Key | What | Compared by |
|---|---|---|
| `title` … `year` | a name field: value and its mark (hint / lock) | both |
| `entry` | `db_status`, source, id, url, note, cover url, `data_status`, `data_note`, `db_checked_at` | all |
| `rejected` / `approval` / `data_approval` | wrong DB entries / `user_approved` / `data_approved` | all |
| `local_only` | marked as local only | all |
| `cover` | `cover_source`, path, hash of the image (both images are kept, also when only the source changed), where an automatic one came from (`covers.origin_of`) | source and image |
| `video` | `preferred_source_id` | id |
| `file` | the `AudioFile` row | exists, which source, type (not its [loudness](files.md#normalizing)) |
| `source:<id>` | one of the song's sources (the whole row) | its marks: wrong, suggestion, replacement, origin, song |
| `playlist:<id>` | in the playlist, at which position | in it or not |
| `state` | bookkeeping: `db_dirty`, `db_edited`, `db_stale`, `db_previews`, name source, `category_source`, `series_id` | (never compared) |

`state` alone makes no entry and never blocks an Undo. A YouTube title change of a source, a reorder of a playlist and
a file renamed after a name change don't count as changes of the part.

## Undo (`history.undo`)
In LibSync an Undo is done completely or not at all ([files.md](files.md#all-or-nothing)), except for what the table says.

| Partly done | What happens |
|---|---|
| Your own cover, or an automatic one whose picture is gone, after 30 days | everything else is undone; the page says so before (*without the cover*, your own) and after. The picture can't be loaded just now: nothing is undone |
| *Undo for all* | song by song: the ones that can't be undone stay as they are and are named |
| YouTube did some steps and refused one, or LibSync's part failed after YouTube's | nothing is undone in LibSync; the job names the playlists, the History has the steps |
| Not ticked: *Also undo on YouTube* | the song shows what differs |

Puts back the "before" of every row, in this order: sources, video, playlists, file, cover, entry, wrong entries,
approvals, local only, names (with their marks; a title follows `aliases.follow`). `state` columns are put back only where they are
still as the action left them. Then the file is renamed and tagged (`after_track_change`).

The Undo is an entry of its own (`undo_of`, "Undo: …"); the undone entry gets `undone_by`. Undoing an Undo is a redo
("Redo: …"). An entry is in effect when it was undone an even number of times (`history.in_effect`).

**Refused** (the button is disabled and says why, `history.undo_problem`):
- a job works on the song (`jobs.pending_for`)
- a later entry that is in effect changed one of the same parts ("undo that first"); undo and redo entries never block
- a part isn't as the action left it any more (for example the page judged the Data of an old song meanwhile; a suggestion that the daily
  clean-up deleted doesn't count)
- the file from before is no longer kept, or its video is gone ([kept covers and files](#kept-covers-and-files-this-computer)); only the cover
  changed and the one from before isn't kept
- the source from before is unknown, or belongs to another song now
- the same video was downloaded again in the same type: nothing to put back
- a merge; an entry with nothing LibSync can undo (only YouTube steps, or only sources it found)

**An undone format clean-up** isn't done again at the next start while the names are what the Undo put back.

**What Undo can't take back:** sources an action found stay the song's sources (unused). Import, Merge, Delete Song and
the deletion of untracked songs have no Undo.

**An automatic search undone** (Search DB, Use found DB Entry, the lookup after a new
video, Check Video's recovery): the next search may find the same entry again. The page says so
and names the two ways to keep it: *Mark wrong DB Entry*, or lock the names (`app.UNDO_SEARCH_NOTE`, a `banner warn`).

## Merged songs
A merge (`duplicates.merge`) moves the other song's entries and rows to the kept song (`history.move_entries`):
`Action.merged_into` is the merge entry, `batch` is cleared (*Undo for all* leaves them out). `history.page` shows
them folded under the merge entry ("From the merged song “…”", entry `merged`), without Undo (`undo_problem`); they
never block an Undo of the kept song's own entries. A song merged twice: all its entries go under the newest merge.

## Kept covers and files (this computer)
In `local_dir()\history` (`%LOCALAPPDATA%\LibSync\history`), not in the library: Undo of these works only on the
computer that did the action.
- **Audio from a video that still works isn't kept** (`history._from_a_working_video`: a YouTube source of the song, as far as LibSync knows not
  gone or 18+, and the file's length is the video's within 1 s, `LENGTH_OFF`: nobody cut it). The row says `again` instead of `kept`; the old file is
  deleted once the action is saved and the song has its new one (`history._drop`). Any other file is kept: without a video, video gone, cut.
- **Undo loads first what isn't kept** (`history.to_load`, then `app.job_undo` in the audio lane): the file from its
  video in the type it had (`download.fetch_again`), an automatic cover from its address (`covers.load_origin`). The button says so, *Undo for all*
  asks. No audio file: nothing is undone, the job says why. Order with YouTube: load, YouTube, LibSync.
- The Audio File row says what a file was converted from ("mp3, converted from opus"; `Recording.converted_from`).
- A cover that is no longer kept and can't be loaded: the rest of the entry is undone, the cover stays as it is, and the page or the job says so
  (`history.cover_left`).
- `covers\<sha1>.jpg`: both images of every changed cover (by their hash: a redo needs the new one too). Replayed
  jobs: [replay.md](replay.md).
- `files\<id>-<name>`: a song's file that an action replaced (`download_track` with *Overwrite*, `history.keep_file`)
  instead of the Recycle Bin, and the file an Undo takes away. Outside of an action, as before: Recycle Bin.
- Kept for `KEEP_DAYS` (30) from the day they were replaced: `history.prune_kept`, whenever something new is kept and in the
  [daily clean-up](data-locations.md#the-daily-clean-up) (files to the Recycle Bin). An older Undo that needs the file is refused.

## YouTube
The YouTube changes of an action are rows of its entry (`kind` youtube, `history.youtube_step`): playlist, video,
insert or remove, position, and YouTube's refusal if any. They come from *Replace Video on YouTube*
(`untracked.replace_on_youtube`) and from actions with YouTube ticked
([youtube-account.md](youtube-account.md#order-youtube-first-then-libsync)). An entry with only such steps is a half done action.

Undo of such an entry asks first (`app.ask_undo`): *Also undo on YouTube*, unticked like the other YouTube tick boxes,
not offered without the sign-in. Ticked, `job_undo` first reverses the steps on YouTube, newest first (a video LibSync added is
taken out, one it took out goes back to its position), then undoes the entry in LibSync; the steps are part of the Undo, so a
redo can do them again. If YouTube refuses, nothing is undone (`history.undo_problem` is asked before YouTube). Unticked, the song shows what
differs (*Not in playlist* / *Still in playlist*). YouTube can't take back a video that is gone, and a playlist YouTube
sorts itself gets the video back, not its place. An Undo of an import's video change goes back to the old video while the YouTube
playlist has the new one: the song shows *Not in playlist*, as it should.

## Entries from before actions were kept
Old History rows are entries of their own (key `legacy`), named after their origin. Their Undo puts back the value
only (no mark was recorded): a name of the entry's set (title, artist, version, series) marks the Database as *Search
DB*.
