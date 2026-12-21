# Actions, History and Undo: review and plan (2026-12-21)

A closer look at what each action writes to a song's History, how Undo behaves, and which combinations go wrong,
followed by a plan that also covers YouTube. Nothing was changed. Line numbers are as of commit `98f02b5`.

## How it works today, in short
- The History is the `ChangeLog` table: one row = one field, old → new, with an `origin`.
- Rows are written in only five places:
  - `edits.set_field`: any field change
  - `naming.log_net_changes`: after a search, the net change per name field
  - `videos.use_upload`: field `video`
  - `duplicates.merge`: field `merged`
  - `app.job_artist_cleanup`: a hand-written row for a locked artist
- Undo ([edits.py:87](../../music_organizer/services/edits.py#L87)) works on one row:
  - it is refused if the field's current value isn't the row's new value
  - otherwise the attribute is set back directly and an `undo` row is added
  - a `video` row goes to `videos.undo_video_change`
- The Undo button ([track.html:242](../../music_organizer/templates/track.html#L242)) shows on every row that isn't undone and
  whose origin isn't `undo` or `merge`.

So the History is a log of **field values**. Most of what actions change isn't a field value: the database entry,
approvals, hints and locks, the cover, the file, sources, playlists and YouTube. None of that is recorded.

---

## 1. What each action records

✅ recorded and undoable · ⚠️ recorded, but Undo is partial or misleading · ❌ not recorded

| Action | What it changes | In the History |
|---|---|---|
| **Search Databases** / Recheck changed / Use found DB Entry / Add own DB Entry | names, year, entry (`db_*`), Data judgement, `data_approved` (Use found), DB approval and one wrong mark (own entry), database cover | ⚠️ names (net) and year. ❌ entry, judgement, approvals, wrong mark, cover |
| **Approve without DB Entry** | entry removed, names back to the video, year removed, `user_approved` | ⚠️ names and year. ❌ approval, removed entry |
| **Remove DB approval** | `user_approved` | ❌ |
| **Remove DB Entry** / **Mark wrong DB Entry** | entry, wrong mark (`db_rejected`), approvals, Data, cover → thumbnail, names, year | ⚠️ names and year. ❌ everything else |
| **Forget wrong DB Entries** (all / one) | `db_rejected`, Check DB | ❌ |
| **Fill in Data automatically** | names, hints dropped, a hinted year cleared, Data | ⚠️ names. ❌ hints, year (see 2.10), Data |
| **Approve / Remove Data approval** | `data_approved` | ❌ |
| **Edit a field** (hint / lock), bulk set | value, hint/lock mark, `db_dirty` / `db_edited` | ⚠️ the value only, and only if it changed. Locking a field without changing its value: ❌ nothing |
| **🗑 Reset field** | mark removed, value from the video | ⚠️ value (origin `reset`). ❌ the mark |
| **Automatic Cover / Use YouTube thumbnail / Upload my own Cover / No cover** (also bulk) | cover image and `cover_source` | ❌ and the old image is overwritten in place (`covers/{id}.jpg`) |
| **Download** | the file | ❌ |
| **Choose an upload** (Replace locally, Add video link, *Use this*) | video, replacement flag, suggestions discarded, then a search | ✅ `video` (Undo also starts a new lookup) |
| **Replace song on Youtube** | as above, plus YouTube playlists | ⚠️ `video` only. Undo reverts LibSync, so the song then shows *Not in playlist* |
| **Wrong song** on one of the song's uploads | source marked wrong; **if it was the video, the song has none** | ❌, including the video change (see 2.6) |
| **Forget / Forget wrong sources**, *Find something else*, *Previous upload* | wrong marks of sources | ❌ |
| **Check Video** | video state | ❌ (a fact from YouTube, fine) |
| **Reset Song** | names, year, video, uploads deleted, hints, locks, approvals, entry, wrong marks, cover | ⚠️ names, year, `video` (origin `reset`). ❌ everything else |
| **Add to / remove from playlist**, reorder, YouTube tick box | playlist entries, YouTube playlists | ❌ |
| **Playlist default category** | category of songs whose category is a guess | ✅ (origin `playlist`), but see 2.3 |
| **Merge into this song** | the other song is gone | `merged`, no Undo (by design). The other song's History is deleted |
| **Delete Song** | everything | the History is deleted with the song |
| **Names page** (★, merge, change spelling) | song titles, artists, series | ✅ per song (origin `cleanup`) |
| **Import** | creates the song | ❌ no entry ("No changes yet") |
| **App start: artist cleanup** | artist, title, variant | ⚠️ artist and title. ❌ variant ([app.py:2948](../../music_organizer/app.py#L2948)) |

---

## 2. How Undo behaves

### 2.1 Undo goes around `set_field`
[edits.py:100](../../music_organizer/services/edits.py#L100) uses `setattr`. As a result:
- **No `db_dirty`** for title, artist, series or variant: undoing an edit of the artist keeps the Database green
  with the old entry, although the names no longer match it. **No `db_edited`**: *Recheck changed songs* doesn't
  pick it up.
- **No `aliases.follow`** for a title: the Names page keeps the undone title as the library name until the next app
  start (when `aliases.tidy` fixes it).
- **No normalization** of artist or variant. That is harmless while the old value came from `set_field`, but not for
  `cleanup` rows (2.3).

### 2.2 Undo leaves the hint or lock of the edit it undoes
Example: you type the hint "Lisa" in place of the automatic "LiSA", then press Undo. The value is "LiSA" again, but
the field is **still a hint** (💡). It now shows the app's old value as yours. Consequences:
- a hint counts as "what the video says" when the Data is judged ([fields.md](../fields.md)), so it can hide a
  conflict
- the next search doesn't rebuild the field from the video
- for a lock, automation never touches the field again

The same happens the other way round: 🗑 *Reset field* removes the mark, and undoing its row restores the value
**without** the mark.

### 2.3 Undoing an automatic change doesn't last
Undo puts the value back, but the field stays automatic, so whatever made the change makes it again:
- **`database` / `re-detect`** (a search): the next search writes the entry's name again.
- **`cleanup`** (format clean-up at app start): `artist_cleanup_needed` runs at **every start**. Undo "A, B" → "A feat.
  B", and the next start silently writes "A, B" again, with a new History row.
- **`playlist`** (default category): `category_source` stays `playlist`, so the next keystroke in the playlist's
  category box writes it again.

The button promises more than it does. See the plan (4.2) for what it should do instead.

### 2.4 Undoing one name of a search leaves the entry
A search changes names *and* the entry together. Undoing the title row of a search leaves the song **Database green,
Data "confident"** with a title the entry doesn't have, and nothing marks it for a new check. The state colours then
claim something that isn't true.

### 2.5 The order check uses values only
The check "was it changed again afterwards?" compares values, not history. Example:
- A: `x → y`
- B: `y → x`
- C: `x → y`

Undo on **A** is accepted (the value is `y`) and sets `x`. That jumps over B and C, which both stay "not undone".
The fix is to refuse when a later row for the same field exists that isn't undone.

### 2.6 The video chain breaks
- **The label includes the title.** `undo_video_change` compares `log_label(current)` ("Title (youtube:id)") with the
  row. But `snapshot_source` updates `Source.title` at every *Check Video*, playlist read or Wayback recovery
  ([youtube_playlist.py:75](../../music_organizer/importers/youtube_playlist.py#L75)). After the uploader renames the video,
  Undo says "*changed again afterwards*" although nothing changed. It should compare the `(platform:id)` key only.
- **"Wrong song" on the current video** sets `preferred_source_id = None` without a row
  ([app.py:2184-2186](../../music_organizer/app.py#L2184-L2186)). After that:
  - every older `video` row can no longer be undone (the current label `""` ≠ its new value)
  - the next upload you choose is logged as `"" → new`, and its Undo leaves the song **without a video**
- **The file isn't part of it.** With *Overwrite*, the file is made from the new upload and the old file goes to the
  Recycle Bin. Undo switches the video back but keeps the new file (`AudioFile.source_id` still points to the undone
  upload), and the lookup job doesn't download again because a file exists.
- **Reset Song deletes uploads** (`videos.reset_uploads`), so undoing a `video` row from before the reset fails with
  "*no longer known*".

### 2.7 Undo while a job works on the song
Undo, every edit and every row action are allowed while the song shows "Checking…". **I tested this:** a check keeps
the database locked for writing from its first write until the song is done, including during the online lookups
(experiment with the app's engine: an edit from the page waited 3.6 s for a 4 s "check"). With `timeout: 30`
([db/session.py:34](../../music_organizer/db/session.py#L34)), a check that takes longer makes the edit fail with
"database is locked". Long checks happen with iTunes pacing and AniList `Retry-After`. When it doesn't fail, one of
two things can happen:
- **Undo waits, then writes.** Its check "was it changed again?" was made before the job wrote. It then puts the old
  value over the search result.
- **Undo commits before the job writes that field.** The job then writes its own value. The row says *undone*, but
  the value is the job's.

Merge already refuses while a job works on either song. Undo and edits don't.

### 2.8 Other details
- The Undo route ignores `track_id`: `/tracks/1/undo/<id of a row of song 2>` undoes song 2's change.
- No redo: the `undo` row has no button. Getting the value back means typing it again.
- Bulk actions (set a field on 40 songs, Reset 40 songs) can only be undone song by song, row by row.
- **Origins are technical words.** `reset` is used by four actions (🗑, Reset Song's video, the year leaving with an
  entry, Mark wrong). `re-detect` is shown for "names back to the video" during a search. The History doesn't say
  which **action** did something.
- The button is shown on rows that can't be undone any more (changed again, upload gone); the error comes only after
  the click.

### 2.9 Undo and the YouTube side
Documented: Undo never changes YouTube. But nothing tells you so at the moment of the Undo. After undoing a *Replace
song on Youtube*, the song's Video shows *Not in playlist* / *Still in playlist* with no hint why.

### 2.10 Fill in Data loses a hinted year
[app.py:747-749](../../music_organizer/app.py#L747-L749): a hinted year is set to `""` directly (no row). Without an entry
nothing fills it again, so the year is gone and the History doesn't show it.

---

## 3. Combinations that behave unexpectedly

| Combination | What happens |
|---|---|
| Approve without DB Entry, then Undo a name row from before | The approval stays and the Data counts as approved, now for names you didn't approve. |
| Mark wrong DB Entry, then Undo its `year` row (origin `reset`) | The rejected entry's year comes back on a song without an entry. |
| Manual category edit, then Undo | The value is back, but `category_source` stays `manual`: playlist default categories never apply to the song again. |
| Edit a field during a check | The edit waits for the check, or fails after 30 s (2.7). The check's `run_check` restores 12 fields when offline, so an edit of those made meanwhile is overwritten. |
| Undo a `video` row that came from an **import** (a found upload that turned up in your playlist) | LibSync goes back to the old video, while the YouTube playlist has the new one: *Not in playlist*. |
| Merge, then look at History | The kept song's rows remain; the other song's are deleted. Its `video` rows referred to uploads that now belong to the kept song: their Undo is gone. |
| Undo a `cleanup` row, restart | Silently redone at start (2.3). |
| Lock a field without changing it, then look at History | Nothing: locking and hinting are invisible unless the value changes. |
| Reset Song, then Undo its `video` row | Only the video goes back; the hints, locks, entry, wrong marks, cover and found uploads stay reset. |
| Upload my own Cover over another own cover | The confirmation says so, and the old image is overwritten with no way back. |

---

## 4. Plan

### 4.1 Principles
1. **One action = one History entry.** It is named and shown with its icon from `ACTIONS` (*Mark wrong DB Entry*, *Search
   Databases*, *Replace song on Youtube*), with what it changed underneath: names, hints/locks, entry, approvals, cover,
   file, video, sources, playlists, YouTube.
2. **Undo works on the whole action** for that song. A bulk action can be undone for all its songs at once (same
   batch).
3. **Undo is an action too.** Its own entry ("Undo: Mark wrong DB Entry") can be undone, which gives redo for free.
4. **Undo restores the state from before**, including the marks, the entry and the approvals. It is refused, with the
   reason shown on a disabled button, when something the action changed was changed again by a later action that
   isn't undone. The button doesn't promise what it can't do.
5. **No Undo while a job works on the song** (as merge does), and none of the song's edits either. The button says
   "*a job works on this song*".
6. **YouTube changes are recorded step by step** and undone on YouTube only when you tick it, with the same
   confirmation pattern as adding to a playlist.

### 4.2 How: a snapshot around each action instead of logging field by field
A new `services/history.py`:

```python
with history.action(session, "db_wrong", track, batch=...) as act:
    reject_entry(session, track)          # unchanged code
# at the end: the song's state is compared with the snapshot taken at the start, and the differences are saved
```

- **The snapshot is a fixed list of what the song's state is made of:**
  - names and year
  - `locked_fields`, `hinted_fields`, `category_source`, `name_source(_url)`
  - the entry: `db_status`, `db_source`, `db_id`, `db_url`, `db_note`, `db_cover_url`, `db_rejected`, `db_dirty`,
    `db_edited`, `db_stale`
  - approvals and Data: `user_approved`, `data_*`
  - the cover: `cover_source`, `cover_path` plus an image version
  - `preferred_source_id`
  - the song's sources: `rejected`, `replacement`, `suggested`, and the rows themselves
  - its playlist entries with their positions
  - its file: path and `source_id`
- **Why a snapshot:**
  - it catches every change, including the ones that bypass `set_field` today (artist cleanup's variant, Fill in
    Data's year, Wrong song on the video, Reset Song's deletions)
  - the net change is automatic, so `naming.log_net_changes`, `last_log_id` and the 12-field save/restore in
    `run_check` can go
- **What stays:** `set_field` keeps normalizing values and setting marks.
- **Tables:**
  - a new `Action`: id, time, action key, label, batch, track, `undo_of`, `undone_by`, origin (you / automatic)
  - `ChangeLog` rows gain `action_id`, a `kind` (field, mark, entry, cover, file, video, source, playlist, youtube)
    and JSON old/new values
  - old rows stay and show as single-field entries with today's Undo
- **Undo = apply the "before" values** of the entry's rows, if every current value still equals its "after" value.
  Otherwise it is refused and the refusal names what changed. The undo runs through the same `history.action`, so it
  is logged like any action.

What that needs underneath:
- **Covers keep their old image.** `covers/{id}-{n}.jpg` instead of overwriting `covers/{id}.jpg`. Images no History
  entry refers to any more are deleted (for example after 30 days, or when the entry is no longer undoable).
- **Overwritten files are kept for a while** in `.libsync\replaced\`, instead of the Recycle Bin, so Undo of
  *Replace* with *Overwrite* can put the old file back. They go to the Recycle Bin after 30 days. Recycle Bin
  behaviour stays the same for deletions you asked for.
- **Reset Song keeps the rows of the uploads it forgets** (as JSON in its entry), so its Undo can bring them back.
- **Short write transactions.** A check does its online work first and writes at the end (as the rule "go online before
  renaming files" already asks for files). This fixes 2.7 for every page action, not only Undo.

### 4.3 What an automatic action's Undo means
Search, Fill in Data, cleanup and playlist category become actions with origin "automatic" or "job" and are undone
as a whole. For example, undoing *Search Databases* brings back the previous entry, names, judgement and cover.

The question is what stops the next search from doing it again. My recommendation is that the Undo message says so,
and offers the two real ways out: *Mark wrong DB Entry* (that entry never again), or lock the field. Turning an undone
value into a hint on its own would be a surprise.

### 4.4 YouTube
What LibSync changes on YouTube today, and what can be undone:

| YouTube change | Undo on YouTube | Possible when |
|---|---|---|
| Add to playlist (tick box) | remove the video again | always (50 units) |
| Remove from playlist (tick box, Delete Song with the video not kept) | insert it again at its place | the video still exists and is public or unlisted; a playlist YouTube sorts itself only gets it back, not its place |
| Replace song on Youtube | insert the old video at the new one's place, then remove the new one | the old video is still there. **Not for a dead video** (the usual case): YouTube refuses to insert a deleted or private video |
| Delete an untracked video (Import page) | insert it again | as for remove; recorded in a library-wide list, not a song's History (4.5) |

How:
1. **Every YouTube step is a row of its action** (`kind = youtube`): playlist, video id, insert or remove, the place, the
   neighbours before and after, the playlist item id, and the result (done / refused with YouTube's reason).
   - The neighbours matter: positions shift as the playlist changes, so the place is found again by the video that
     was before it.
   - `youtube_account.insert_video` must return the new item id; the API answers with it.
   - Today a step is "noted at once" in `Untracked`. Then it is noted in the action too, in the same commit.
2. **The Undo confirmation** of an action with YouTube steps has a tick box, *Also undo on YouTube* (unticked, like
   *Also remove it from the YouTube playlist*), with the same `why_not` reasons:
   - not signed in
   - the old video is gone (checked with `video_states`, 1 unit, before the window opens)
   - the playlist is sorted by YouTube (back, but not in its place)
   - the quota is used up today

   The note says what it costs (50 units per step). Unticked, LibSync is undone and the song shows *Not in playlist*,
   as now, but the entry then says "*not undone on YouTube*" and keeps a button *Undo on YouTube too*.
3. **The YouTube part runs as a job** (`youtube` kind), each step noted at once. If YouTube refuses one, the rest of
   that playlist isn't tried (as today), and the entry lists what is left.
4. **LibSync first, then YouTube.** For an undone replace, LibSync goes back to the old video at once. YouTube follows
   in the job; whatever fails there shows as a mismatch, as for any refused change.
5. **PRIVACY.md** must say that playlist item ids and positions are stored in the History.

What stays impossible, and the History says so on the entry:
- putting back a video YouTube has deleted or made private, which covers replacing a dead song
- the exact place in a playlist YouTube sorts by date or popularity
- anything after the YouTube account is signed out (until you sign in again)
- changes made on YouTube outside LibSync (they are facts the next check reads, not actions)

### 4.5 Actions that aren't about one song
Delete Song, Merge, Delete untracked, delete a playlist and the Names page change many songs or remove the song whose
History would hold them. A small **Recent actions** list (Settings, or a jobs-panel link) shows the last 30 days of
`Action` rows without a living song:
- **Delete untracked video:** Undo re-inserts it on YouTube (4.4).
- **Delete Song with the file kept:** an import of that file is already the same song (LIBSYNC tag). Undo can simply be
  "Import it again" plus re-inserting its videos on YouTube.
- **Delete Song without the file, and Merge:** keep no Undo, as today, unless a full tombstone (the song's rows as
  JSON) is wanted. That is possible, but it is the largest piece of work here for the rarest case.

### 4.6 Order of work
1. **Fixes without the new design** (small, each with a test):
   - compare video Undo by `(platform:id)` (2.6)
   - log *Wrong song* on the current video as a `video` row (2.6)
   - refuse Undo while `jobs.pending_for(track)` and check `track_id` in the route (2.7, 2.8)
   - Undo restores the mark the edit changed and goes through the side effects of `set_field` (`db_dirty`, `follow`)
     (2.1, 2.2)
   - refuse Undo when a later row for the field isn't undone (2.5)
   - log Fill in Data's year and artist cleanup's variant (2.10)
2. **Short write transactions** in the song jobs (2.7). This is independent of the History, but Undo during a check
   is only safe after it.
3. **`history.action`, the `Action` table, the History grouped by action** with action names, and Undo / redo of a
   whole action. Start with the LibSync-only actions in section 1: entry, approvals, marks, sources, playlists.
4. **Covers and files kept for Undo** (`covers/{id}-{n}.jpg`, `.libsync\replaced\`).
5. **YouTube steps recorded, then undone** with the tick box (4.4).
6. **Recent actions** for deletions and Import-page deletes (4.5).
7. Remove what the snapshot replaces: `log_net_changes`, `last_log_id`, the save/restore in `run_check`, and per-field
   Undo for new entries.

### 4.7 Decisions for you
1. **Undo per action (recommended) or keep per field as well?** Per field only makes sense for your own edits. It could
   stay for those (one action = one field there anyway).
2. **Undo of an automatic search:** restore the whole previous state and explain how to keep it (recommended), or
   restore and make the old values hints?
3. **How long to keep replaced files and old covers:** 30 days? In `.libsync` they are synced with the library
   (Syncthing). Alternatively `%LOCALAPPDATA%`, which makes the Undo work only on this computer.
4. **Delete Song without the file and Merge:** stay without Undo, or a tombstone?
5. **YouTube Undo:** ticked by default when possible, or always unticked like the other YouTube boxes (recommended,
   since it costs quota and a video may be gone by the time you undo the undo)?
