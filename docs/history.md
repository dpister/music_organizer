# History and Undo

Code: `services/history.py` (entries, Undo), `app.undo` / `app.undo_entry` / `app.job_undo_youtube` (routes and the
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
- `join`: a job that finishes what a button started goes on with the button's entry. *Replace song locally* /
  *Use this* / *Add video link* and the lookup after it (`job_after_pick`: search, cover, file) are one entry. The job is
  submitted once the button's entry is saved (`history.after_commit`).
- `merge_within`: typing a playlist's default category makes one entry per song, not one per key.

### The parts of a song's state (`history.snapshot`)
| Key | What | Compared by |
|---|---|---|
| `title` … `year` | a name field: value and its mark (hint / lock) | both |
| `entry` | `db_status`, source, id, url, note, cover url, `data_status`, `data_note`, `db_checked_at` | all |
| `rejected` / `approval` / `data_approval` | wrong DB entries / `user_approved` / `data_approved` | all |
| `cover` | `cover_source`, path, hash of the image | source and image |
| `video` | `preferred_source_id` | id |
| `file` | the `AudioFile` row | exists, which upload |
| `source:<id>` | one of the song's uploads (the whole row) | its marks: wrong, suggestion, replacement, origin, song |
| `playlist:<id>` | in the playlist, at which position | in it or not |
| `state` | bookkeeping: `db_dirty`, `db_edited`, `db_stale`, `db_previews`, name source, `category_source`, `series_id` | (never compared) |

`state` alone makes no entry and never blocks an Undo. A YouTube title change of an upload, a reorder of a playlist and
a file renamed after a name change don't count as changes of the part.

## Undo (`history.undo`)
Puts back the "before" of every row, in this order: uploads, video, playlists, file, cover, entry, wrong entries,
approvals, names (with their marks; a title follows `aliases.follow`). `state` columns are put back only where they are
still as the action left them. Then the file is renamed and tagged (`after_track_change`).

The Undo is an entry of its own (`undo_of`, "Undo: …"); the undone entry gets `undone_by`. Undoing an Undo is a redo
("Redo: …"). An entry is in effect when it was undone an even number of times (`history.in_effect`).

**Refused** (the button is disabled and says why, `history.undo_problem`):
- a job works on the song (`jobs.pending_for`)
- a later entry that is in effect changed one of the same parts ("undo that first"); undo and redo entries never block
- a part isn't as the action left it any more (for example the page judged the Data of an old song meanwhile)
- the cover or file from before is no longer kept, the upload from before is unknown, or belongs to another song now
- a merge; an entry with nothing LibSync can undo (only YouTube steps, or only uploads it found)

**An undone format clean-up** isn't done again at the next start while the names are what the Undo put back.

**What Undo can't take back:** uploads an action found stay the song's uploads (unused). Import, Merge, Delete Song and
the deletion of untracked songs have no Undo.

**An automatic search undone** (Search Databases, Use found DB Entry, Fill in Data automatically, the lookup after a new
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
- `covers\<sha1>.jpg`: both images of every changed cover (by their hash: a redo needs the new one too). Replayed
  jobs: [replay.md](replay.md).
- `files\<id>-<name>`: a song's file that an action replaced (`download_track` with *Overwrite*, `history.keep_file`)
  instead of the Recycle Bin, and the file an Undo takes away. Outside of an action, as before: Recycle Bin.
- Kept for `KEEP_DAYS` (30): `history.prune_kept`, whenever something new is kept (files to the Recycle Bin). An older Undo that needs them is refused.

## YouTube
The YouTube changes of an action are rows of its entry (`kind` youtube, `history.youtube_step`): playlist, video,
insert or remove, position, and YouTube's refusal if any. They come from *Replace song on Youtube*
(`untracked.replace_on_youtube`) and from adding / removing songs with YouTube ticked (`job_change_youtube`, which
writes them into the button's entry).

Undo of such an entry asks first (`app.ask_undo`): *Also undo on YouTube*, unticked like the other YouTube tick boxes,
not offered without the sign-in. Ticked, `job_undo_youtube` reverses the steps newest first (a video LibSync added is
taken out, one it took out goes back to its position) and writes them as steps of the Undo, so a redo can do them
again. What YouTube refuses is in the jobs panel and shows as a mismatch on the song. Unticked, the song shows what
differs (*Not in playlist* / *Still in playlist*). YouTube can't take back a video that is gone, and a playlist YouTube
sorts itself gets the video back, not its place. An Undo of an import's video change goes back to the old video while the YouTube
playlist has the new one: the song shows *Not in playlist*, as it should.

## Entries from before actions were kept
Once, when the `action_id` column is added (`db/session.py` → `history.migrate_legacy`), every old row becomes an
entry of its own, named after its origin. An undone row is paired with the undo row that undid it. Its Undo puts back
the value only (no mark was recorded): a name of the entry's set (title, artist, variant, series) marks the Database
as *Check DB*. Old `video` rows find their upload by `(platform:id)`.
