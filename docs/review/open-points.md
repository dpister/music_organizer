# Open points from the reviews

The living list of what the code review and the History and Undo review of 2026-12-21 left open (both in git
history: `docs/review/code-review-2026-12-21.md`, `docs/review/history-undo-review-2026-12-21.md`; the numbers are
theirs). Each point says what it needs. Update it when one is done or decided. Last update: 2026-12-22.

## Waiting for a decision
Nothing.

## Moved to plans
- **Performance before the full library import** (built 2026-12-22; plan in git history, `docs/plans/performance.md`):
  the database lock (replay units, [replay.md](../replay.md)), the artist index, `run_check`'s save and restore,
  `untracked_count()` on every page, the cost of `library_state` ([pages.md](../pages.md)).
- **Matching rework, later** ([plans/matching-rework.md](../plans/matching-rework.md)): 3.8, 4.1, 4.2, 4.4's cleanup
  of `_localized_artists`, and game music.

## Code review: still open
- **2.5 One-time migrations that run at every start** (medium). Each is permanent code for something that happened
  once: in `db/session.py` the `user_approved` and `db_edited` backfills and `_migrate_hints`; in `aliases.tidy`
  `_titles_to_songs` (kind `"title"` → `title:<id>`), the `guess` and the `series_id` backfills;
  `naming.tidy_series_aliases` (junk and mixed artist names); `matching.judge_unjudged` (songs from before the Data
  state). A table of migrations that are done (name → done) lets them run once and be deleted later; it also makes the
  start faster (`aliases.tidy` loops `while True` over every alias kind, reading all rows again after each merge).
- **3.3 One action table** (large). `row_action` (`ROW_ACTIONS`), `detail_action` (`SONG_ACTIONS`) and `bulk_edit`
  dispatch the same actions under different names (*Mark wrong DB Entry* is `db-notfound`, `wrong` and `reset`; bulk
  `reset`, `reset-song` and `reset:<field>` mean three things) and with different guards (`detail_action` accepts a
  doubt only with an id; `row_action`'s `db-accept` doesn't check). One table (key → function, guard, job or not) for
  all three replaces most of `bulk_edit`'s if-chain. Its docstring lists 6 of about 25 actions, including the removed
  `redetect`. Keep the History keys (`ROW_KEYS`, `SONG_KEYS`) working.
- **3.6 "Same title, same variant, an artist in common"** (small), written three times: `untracked._twin`,
  `untracked.same_names` and the `names` sign of `duplicates.find`. One function.
- **3.7 Title clean-up regexes** (medium), overlapping and slightly different: `matching.clean_db_title` (version,
  producer, `<AM>`), `matching._base_title` (everything after `(` or ` - `), the remix / edit / version regex in
  `anime_info.enrich_anime`, `title_parser.without_edit_kind`, and for series `naming.series_display` /
  `clean_series_name` / `title_case`.
- **3.9 Tidying alternative names at start** (small) is split: `naming.tidy_series_aliases` deletes junk and mixed
  artist names and cleans series names, then calls `aliases.tidy`, which deletes multi-artist names. Both belong in
  `aliases`; the deletions also go around its functions.
- **3.12 The untracked video entry dict** (small) is built in `untracked.compare` (`_KEPT`) and again by hand in
  `untracked._now_in`.
- **4.3 `aliases.add`** (medium). The library name's own row is made first, held back and stored only with the first
  other name (or at the end, if hinted); on top come the title special cases (the group re-canonicalized to `given`),
  the `manual` / `guess` / `different` checks inside the loop, and `i == 0` meaning "the library name". Split "find the
  group" from "add the names to it".
- **5.2 Tests missing** (medium): `musicdb` parsing, `youtube_account` (only monkeypatched in test_untracked),
  `export/playlists`, `tagger` round trips, `covers` (no network: saved answers); `check_track`'s retry when the anime
  databases swap title and artist after the MusicBrainz artist recordings ran.
- **5.3 UI tests match exact HTML fragments** (medium) (`'lightbulb"></use></svg></span>'`, `"</svg> Mark wrong DB
  Entry"`): every icon or markup change rewrites a batch of tests. A helper "the button for action X is in this HTML"
  (by `ACTIONS` key or a `data-action` attribute) instead.

## History and Undo: still open
- **An undone clean-up comes back at the next start** (2.3; small to medium). The artist clean-up runs at app start for every song
  whose artist isn't in the current format. Undo it, restart, and it is done again.
- **A page view can block an Undo.** `judge_unjudged` judges the Data of songs from before the Data state when a
  page is shown. That is a change after the entry, so an older entry's Undo then says "changed since then".
- **Undo of an import's video change** goes back to the old video while the YouTube playlist has the new one: the
  song shows *Not in playlist*. That is what it should say; noted so it isn't mistaken for a bug.

## Done on 2026-12-22
- Merging two songs (built; plan in git history, `docs/plans/merge.md`): what each song lacks and what changes shown before,
  both ways offered, playlists of both, the YouTube box, the video and cover taken, the merged song's History
  folded under the merge ([duplicates.md](../duplicates.md#merging-two-songs-duplicatesmerge)).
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
  page says above its videos why they can't be removed.
