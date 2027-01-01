# Storage: what LibSync keeps on this computer (not built)

Written 2027-01-01. Comes before the file types and normalizing of [audio-work.md](audio-work.md): converting a library keeps every old file for Undo.

## Measured
`%LOCALAPPDATA%\LibSync` on 2027-01-01: 359 MB (the library's 185 songs: about 1,480 MB).

| What | Where | Size | Kept today |
|---|---|---|---|
| Window's browser data | `webview\` | 196 MB, 156 of it cache | the browser decides |
| Programs (Deno, fpcalc) | `tools\` | 106 MB | for good |
| Previews of the source window | `staging\previews\` | 25.1 MB, 7 files, 6 days old | 1 day, but only looked at when a new one is downloaded |
| Undo: covers | `history\covers\` | 19.3 MB, 116 images | 30 days, only looked at when something new is kept |
| Undo: audio files | `history\files\` | 0; about 8 MB per song | the same, then the Recycle Bin |
| Databases' answers | `cache\answers.sqlite` | 7.2 MB | 30 / 90 days |
| Logs | `logs\` | 4.7 MB | 5 files of 1 MB per log |
| Old answers | `cache.db` | 1.2 MB | nothing reads it |
| Thumbnails of suggestions | `cache\thumbnails\` | 0.1 MB | while suggested |

What can grow: Undo's audio files (today the whole library downloaded again: about 1.5 GB for 30 days; solved by A) and previews (about 25 MB per song whose video is gone).

## Decided
- No size limit, also not for the window's cache. What is kept is cleaned up on time, and Settings shows how much there is.
- Undo gets back what can be had again, instead of keeping everything.

## The parts

### A. Undo without the kept file (`history.py`)
Today one missing cover or file refuses the whole entry (`undo_problem`). New:

| Old file | Kept | Undo |
|---|---|---|
| Audio from a video that still works (`AudioFile.source_id`) | **no**, whatever replaces it: a download, a conversion, the other type | downloads it again, in the type it had |
| Any other audio: your import, its video is gone | 30 days, then the Recycle Bin | puts it back; later refused, as today |
| From a video that still works, but cut: its length differs from the video's by more than 1 s (YouTube's is rounded up) | 30 days | puts it back |
| Automatic cover | 30 days; *Clear* (D) may delete it | puts it back, or loads it again from its address (`covers.cover_origin`) |
| A cover you chose | 30 days | puts it back; later the rest of the entry, and says that the cover is missing |

- So a whole library converted or downloaded again keeps next to nothing. The price: such an Undo needs the internet and about 8 s per song, and the video can be
  gone by then. The confirmation of a bulk conversion or download says both.
- The button says before that it downloads. Order: the download first; it fails: nothing is undone. So such an Undo is a job (`job_undo`).
- "The video works" is what LibSync knew last. Gone at the time of the Undo: refused, with the reason.
- The old file is only deleted when the new one is in the library.
- The same video again in the same type: Undo has nothing to put back, and says so.

### B. Previews and suggestions (`videos.py`)

| The song's video | Suggestions | Their previews |
|---|---|---|
| Gone or 18+, not replaced | stay | stay |
| Replaced | discarded at once, as today (Undo brings them back) | deleted after a day |
| Works | deleted after a week | with them |

- Stays in any case: sources you added or used before, wrong sources.
- A preview that is missing is downloaded when the source window needs it, as today.
- Needs the day a suggestion was found and the day of the replacement.

### C. Cleaning up on time
- Once a day, as a quiet job, not at app start ([states.md](../states.md#app-start)): Undo's files, previews, suggestions, unfinished imports and downloads in
  `staging\`. Never beside a job that uses them.
- `cache.db` is deleted once. So is the old shared `cookies-in-use.txt`, which today goes only at the next call with cookies.

### D. Sizes in Settings (This computer)
One line each with its size, and the total. Counted when the tab opens, not on every page.

| Line | *Clear* |
|---|---|
| Undo files | automatic covers only; the rest can't be had again and keeps its 30 days |
| Previews | yes; not those a job uses |
| Window's cache | yes; probably at the next start, as the window has it open. Only the cache: `Local Storage` has the page's settings |
| Databases' answers | yes: the next searches ask again and are slower |
| Logs | yes: earlier problems can't be looked into any more |
| Programs | no: LibSync needs them |

## Steps
Each with tests and docs, its own commit: 1. C and B · 2. A · 3. D (screenshots).

## Tests
Each row of A, for a download, a conversion and the other type; the download of an Undo fails; the video is gone by then; the new file fails: the old one is still
there; each row of B; the daily job beside a running download; *Clear* leaves files that can't be had again.

## Docs to change with it
[history.md](../history.md) · [sources.md](../sources.md) · [data-locations.md](../data-locations.md) · [pages.md](../pages.md) · [vocabulary.md](../vocabulary.md) first
