# One-time fixes (migrations)

Data saved by an older version is fixed once per library. Delete a fix (and what only it uses) once every library has
been opened by a version that ran it.

## Recorded fixes (`db/migrations.py`)
`migrations.run` at app start (`app.lifespan`, before `aliases.tidy`) runs each `ONCE` entry this library hasn't had,
in order, and records it in the `Migration` table (name → `done_at`). A new library runs them on nothing and records
them too. A name is never reused.

| Name | Since | Fixes |
|---|---|---|
| `hints` | 2026-12-06 | Unlocked manual edits become hints (`hinted_fields` NULL → the fields you last edited by hand, not locked). A NULL `hinted_fields` after it means none. |
| `titles_to_songs` | 2026-12-20 | Title names of kind `"title"` (shared by every song of one name) go to their songs, `title:<id>` (`aliases.titles_to_songs`; [aliases.md](aliases.md#song-titles)). |
| `alias_guess` | 2026-12-09 | Names learned by comparing how names read (`library`, `YouTube title`) get `guess` (`aliases.mark_guesses`). |
| `judge_unjudged` | 2026-12-06 | Songs checked before the Data state get a Data judgement, offline (`matching.judge_unjudged`). |

## Fixes tied to a new or removed column (`db/session.py`)
They run when the column is added or dropped, so only once anyway.

| Column | Since | Fixes |
|---|---|---|
| `track.db_edited` added | 2026-12-07 | Songs waiting for a check with a hint or lock count as edited by you. |
| `source.sound_note` added | 2026-12-22 | A failed sound comparison moves from `unavailable_reason` to `sound_note`. |
| `changelog.action_id` added | 2026-12-22 | The History becomes one entry per action (`history.migrate_legacy`). |
| `track.needs_review`, `track.locked` dropped (`REMOVED`) | 2026-12-22 | A whole-song lock becomes a lock on every field. |

## Not one-time
`aliases.tidy` runs at every start: it is upkeep, not a fix of old data ([states.md](states.md#app-start)). Learning can
still produce what it tidies: `aliases.join` doesn't check artist names, series library names aren't cleaned when
learned, groups get tied to their anime later.
