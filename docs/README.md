# LibSync docs

The docs describe what the code does. Update the matching file with every change; diagnosed failures of check runs go
in [failures/](failures/) (one file per run), ideas not built in [plans/open.md](plans/open.md), what the code reviews left open in [review/open-points.md](review/open-points.md).

| File | About |
|---|---|
| **Songs** | |
| [states.md](states.md) | The five parts of a song's State (Video, Database, Data, Cover, File), app start, invariants |
| [actions.md](actions.md) | Every database, data, cover and song action and what it changes implicitly |
| [fields.md](fields.md) | Automatic / hint / lock; when fields are filled in automatically and when not |
| [uploads.md](uploads.md) | Video states, 18+ and cookies, Check Video, Find another Upload, the upload window, choosing an upload |
| [duplicates.md](duplicates.md) | Possible duplicates, Merge |
| [history.md](history.md) | The History: one entry per action, Undo / redo, kept covers and files, YouTube steps |
| **Names** | |
| [naming.md](naming.md) | What title, artist, variant and category look like |
| [anime.md](anime.md) | Series, Info, seasons, anime lookups |
| [matching.md](matching.md) | Trust, check order, fits the video, fingerprints, voice synths, channel artist, romaji sources |
| [aliases.md](aliases.md) | Alternative names (Names page) |
| **Library** | |
| [sync.md](sync.md) | Library folder and YouTube playlists: untracked songs, imports, deleting |
| [files.md](files.md) | Audio formats, file name templates, tags (`LIBSYNC`), m3u playlists |
| [youtube-account.md](youtube-account.md) | The optional Google sign-in and everything that changes YouTube |
| **App** | |
| [app-lifecycle.md](app-lifecycle.md) | Launcher, server, window, tray, quit/restart, logs, setup/uninstall |
| [data-locations.md](data-locations.md) | Library vs computer data, settings, backups, sync conflicts, moving, programs |
| [migrations.md](migrations.md) | One-time fixes of data saved by older versions, and when to delete them |
| [jobs.md](jobs.md) | Background jobs, lanes, stopping, the jobs panel |
| [replay.md](replay.md) | Replay units: no database write lock while online |
| [pages.md](pages.md) | How the big pages load: rows in bulk and while scrolling, the live poll |
| [ui.md](ui.md) | UI rules (actions, icons, confirmations), busy states, library tabs, search boxes |
| [apis.md](apis.md) | Online services, limits, failures, what is sent |
