# Handoff: merging two songs

**Task:** build [docs/plans/merge.md](../../plans/merge.md): the preferred direction by completeness, *Merge anyway*,
keeping the newer song, playlists of both songs (in LibSync and, with a tick box, on YouTube), the video / cover
fixes, and the merged song's History.

**State (2026-12-22, commit cee5cb8):** nothing built. The merge today is described in
[docs/duplicates.md](../../duplicates.md#merge-into-this-song-duplicatesmerge) and in section 1 of the plan; section 2
lists the cases that go wrong (tested 2026-12-21).

**Decided with the user:**
- The kept song is the truth; incomplete songs should merge into the complete one.
- *Merge anyway* exists and says what is lost.
- Keeping the newer song (same data) is allowed without a warning.
- After a merge the song is in every playlist either song was in.
- The YouTube option is always shown, greyed out without a working sign-in (`app.youtube_access`, `yt.why`,
  `yt.for_playlist(pl)`), unticked by default.
- A merge has no Undo. The other song's History moves to the kept song, read-only and folded under the merge entry.

**Start here:**
- `services/duplicates.py`: `merge`.
- `app.merge_songs` and `app.ask_merge` (the confirmation and its tick boxes).
- `untracked.replace_on_youtube` / `change_on_youtube` (positions, steps), `app.job_change_youtube`.
- `history.youtube_step`, `history.note`.
- `templates/track.html` (the Duplicates section).

**Watch out:** confirmations only in the app's own window (`confirm_attrs` / `confirm_option`). YouTube Data API only
through `youtube_account.call()`; update PRIVACY.md if what is read or changed on YouTube changes. Tests use
`FakeYouTube` in `tests/test_untracked.py`. Update docs/duplicates.md, docs/history.md and
`docs/review/open-points.md` in the same change.
