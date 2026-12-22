# Handoff: short write transactions (the database lock)

**Task:** build [docs/plans/database-lock.md](../../plans/database-lock.md). A song job must not hold SQLite's write
lock while it waits for the network; an edit made meanwhile must not be lost.

**State (2026-12-22, commit cee5cb8):** nothing built. Undo is refused while a job works on the song
(`history.undo_problem`, `jobs.pending_for`). Edits are not refused; they wait, and fail after 30 s.

**Start here:**
- `app.run_check`: start from the video, then `matching.check_track`, then the 12-field save and restore when offline.
- `naming.detect` writes alternative names (`aliases.add`, `tie_series`) while detecting.
- `matching.check_track` (≈260 lines, six stages) sets track attributes as it goes.
- `history.action` / `Recording`: the History entry is a before/after snapshot of the song.

**Order:** follow the plan's "Order of work". Step 1 (a warning in `metadata/http.py` when a thread with an open write
transaction goes online) gives you the list of offending jobs; check it against the plan's table.

**Watch out:**
- Every action on a song still runs inside `history.action` (AGENTS.md). With three steps, the action belongs to the
  write step, and its "before" snapshot is taken there.
- `jobs.track_scope` / `ctx.progress()` per song, `JobCancelled` is a `BaseException`.
- Tests never go online: providers are monkeypatched. `jobs.wait_idle()` in tests that start jobs.
- Run `.venv\Scripts\python -m pytest tests` (544 tests, ~90 s). Update the docs named in the plan in the same change,
  and `docs/review/open-points.md` when done.
