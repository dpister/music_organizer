# Open points from the reviews

The living list of what the two reviews of 2026-12-21 ([code review](code-review-2026-12-21.md),
[History and Undo](history-undo-review-2026-12-21.md)) left open. Update it when one is done or decided.
Last update: 2026-12-22.

## Waiting for a decision
| Point | Where | State |
|---|---|---|
| Merging the History of a merged song | [plans/merge.md §6](../plans/merge.md#6-history) | Recommended: move the other song's entries to the kept song, shown folded under the merge entry, without Undo. Not built. |
| The merge plan (direction, playlists, YouTube box) | [plans/merge.md](../plans/merge.md) | Written; "Merge anyway" and keeping the newer song decided 2026-12-22. Not built. |

## Database lock (History review 2.7)
- **The problem:** a database check takes SQLite's write lock with its first write (the names put back to the video)
  and keeps it until the song is done, also while it waits for the online databases. Any write meanwhile waits, and
  fails after 30 s.
- **Greying out the edits of a song at work (small).** The row and song page already know which songs a job works
  on (`jobs.pending_for`), and the row already refreshes itself until the job is done. Cells, menus and buttons of
  that song can be drawn disabled ("LibSync is working on this song"), and the routes refuse like Undo does.
- **The catch:** SQLite locks the whole database, not one song. An edit of *another* song during a long bulk check
  can still wait.
- **The real fix (bigger):** go online first, write at the end. Plan: [plans/database-lock.md](../plans/database-lock.md). That means splitting `check_track` into a read/online
  part and a write part (code review 4.1). `detect()` writes alternative names while it detects (4.2), so it is
  entangled with that too. The 12-field save and restore in `run_check` (4.5) would go with it.

## Code review: still open
| # | What | Size |
|---|---|---|
| 2.5 | One-time migrations that run at every start (a "done" table so they can be deleted) | medium |
| 3.3 | One action table for row, song page and bulk (`ROW_ACTIONS`, `SONG_ACTIONS`, `bulk_edit`'s if-chain); the `bulk_edit` docstring | large |
| 3.6 | "Same title, same variant, an artist in common" written three times (`untracked`, `duplicates`) | small |
| 3.7 | Title clean-up regexes in five places | medium |
| 3.8 | "Title and artist the other way round" in four places | medium, with 4.1 |
| 3.9 | Tidying alternative names at start split between `naming` and `aliases` | small |
| 3.12 | The untracked video entry dict built twice | small |
| 4.1 | `check_track` as a list of stages | large |
| 4.2 | `detect()` learns names while it detects | medium |
| 4.3 | `aliases.add` | medium |
| 4.4 | `_localized_artists` (O(n²), five exits) | medium |
| 4.5 | `untracked_count()` on every page, `library_state` cost for big libraries; `run_check`'s save and restore | medium |
| 5.2 | Tests missing: `musicdb` parsing, `youtube_account`, `export/playlists`, `tagger` round trips, `covers`; `check_track`'s retry after the artist recordings | medium |
| 5.3 | UI tests match exact HTML fragments; a helper "the button for action X is in the row" | medium |

## History and Undo: still open
- **An undone clean-up comes back at the next start** (2.3). The artist clean-up runs at app start for every song
  whose artist isn't in the current format. Undo it, restart, and it is done again.
- **A page view can block an Undo.** `judge_unjudged` judges the Data of songs from before the Data state when a
  page is shown. That is a change after the entry, so an older entry's Undo then says "changed since then".
- **Undo of an import's video change** goes back to the old video while the YouTube playlist has the new one: the
  song shows *Not in playlist*. That is what it should say; noted so it isn't mistaken for a bug.

## Done on 2026-12-22
- Removed `needs_review`, Re-detect names and the whole-song lock. Old databases drop the columns, and a whole-song
  lock (also from a file's LIBSYNC tag) becomes a lock on every field.
- 1.4: the fingerprint note gives the score of the recording used. 1.5: `Source.sound_note` for failed sound
  comparisons, so a video's own reason is kept and 18+ uploads are compared. 1.6: a year you gave stays in *Fill in
  Data* without an entry. 1.7: the clean-up writes a locked artist through `set_field(force=True)`. 1.8: all five
  slips.
- 2.4: dead code removed (`has_console`, `anime_name`, `approve`'s session branch, `PlaylistsReport.playlists`, `extra`,
  the "checked" bulk action, the empty header, the `learned` comment). `running_label` stays: the templates use it.
- 3.1, 3.4, 3.5, 3.10, 3.11 merged. 3.2 was gone with the History redesign. 4.5's double sort stays: it is the
  simple way to sort strings descending with empty values last.
- 5.1: the old Review link and the assertions about removed UI are gone, and the long page test is three tests.
  5.3: the tray tests no longer wait 1.8 s.
- YouTube options are always shown and greyed out without a working sign-in, with the reason
  (`app.youtube_access`); in the confirmation window the box is dimmed (an unticked one struck through), and the Import
  page says above its videos why they can't be removed. Screenshots: `youtube-greyed-*.png` in this folder.
