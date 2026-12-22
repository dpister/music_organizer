# Handoff: the remaining review points

**Task:** work through [docs/review/open-points.md](../open-points.md), sections "Code review: still open" and
"History and Undo: still open". Keep that file up to date: move what you finish to "Done", with the date.

**State (2026-12-22, commit cee5cb8):** bugs 1.1–1.8 fixed, dead code removed, small duplicates merged.
`needs_review`, Re-detect names and the whole-song lock are gone. What is left is mostly refactoring.

**Not yours:** 4.4 and 4.5 belong to the performance work ([plans/performance.md](../../plans/performance.md)); 3.8,
4.1 and 4.2 to the matching rework, later ([plans/matching-rework.md](../../plans/matching-rework.md)). Merging
belongs to the merge session.

**Suggested order:**
1. Small ones: 3.6 ("same title, same variant, an artist in common" three times), 3.9 (tidying names at start into
   `aliases`), 3.12 (the untracked video entry dict twice).
2. 3.3: one table of actions for the row menus, the song page and bulk (`ROW_ACTIONS`, `SONG_ACTIONS`, `bulk_edit`),
   and an honest `bulk_edit` docstring. Keep the History keys (`ROW_KEYS`, `SONG_KEYS`) working.
3. 2.5: a table of one-time migrations that are done, so their code can be deleted later.
4. 5.3: a test helper "the button for action X is in this HTML", then use it instead of exact HTML fragments.
5. 5.2: tests for `musicdb` parsing, `export/playlists`, `tagger` round trips, `covers` (no network: saved answers).
6. The History points: the artist clean-up redoing an Undo at start, and `judge_unjudged` on a page view blocking an
   older Undo.

**Rules that bite here:** names and icons only from `app.ACTIONS`; metadata edits only through `set_field`; every
action on a song inside `history.action`; aliases only through `aliases.add` / `aliases.join`. Read the matching doc in
`docs/` before changing behaviour, and update it in the same change. Run `.venv\Scripts\python -m pytest tests`.
