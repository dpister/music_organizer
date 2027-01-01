# Storage: what LibSync keeps on this computer (steps 1 and 2 built)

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

### A. Undo without the kept file
Built: [history.md](../history.md#kept-covers-and-files-this-computer). Left for the conversion of a library ([audio-work.md](audio-work.md)): its confirmation says that Undo needs the
internet, about 15 s per song, and that a video can be gone by then.

### B, C. Previews, suggestions, cleaning up on time
Built: [data-locations.md](../data-locations.md#the-daily-clean-up).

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
Each with tests and docs, its own commit: 1. C and B: built 2027-01-01 · 2. A: built 2027-01-01 · 3. D (screenshots).

## Tests
*Clear* leaves files that can't be had again.

## Docs to change with it
[history.md](../history.md) · [sources.md](../sources.md) · [data-locations.md](../data-locations.md) · [pages.md](../pages.md) · [vocabulary.md](../vocabulary.md) first
