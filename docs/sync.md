# Files, library and YouTube playlists: what belongs together

Four things belong to one song, and the database says what is right:

| Thing | Where |
|---|---|
| The song and its video | `Track.preferred_source_id` → `Source` (the database) |
| The video in the YouTube playlist | `Playlist.origin_url`, read with yt-dlp (no sign-in for public and unlisted playlists) |
| The link in the file | the `SOURCE_ID` tag (`youtube:<id>`) and the comment, written by `library.sync_track_file` |
| The file | `AudioFile.path` |

Code: `services/untracked.py` (checks, list), `importers/files.py` (importing files),
`importers/youtube_playlist.py` (importing videos), `templates/_untracked.html`.

## When something is compared
- **Importing a playlist** (Import page): it is read and everything new in it is imported.
- **Check now** (Import page, `job_check_untracked`): the library folder, then every imported playlist. It imports
  nothing: what is missing in the library is listed under *Untracked songs*.
- **On its own** (`app.auto_check`), at app start and whenever the Import page opens: the library folder, and each
  playlist last read more than 6 hours ago (`untracked.CHECK_AGAIN`). It isn't shown in the jobs panel.

The number at "Import" in the navigation bar is how many untracked songs can be imported.

## What a check does
- **Library folder** (`check_files`, only reads the disk): every mp3, m4a and opus file that no song has is listed.
  Hidden folders (`.libsync`, Syncthing's `.stversions`) are left out, and so are files that can't be read as audio.
  The tags of a listed file are read again only when its size or time changed.
  A song's file whose link isn't the song's video gets the right link (and name and tags) written: the database wins.
- **YouTube playlists** (`check_playlists`, one listing per playlist): the videos it has now are kept (`Untracked`
  rows, also of known songs). A known video gets its state from the listing: gone, or back. A listing never shows blocks or age limits (*Check Video* does).
  A playlist that can't be read keeps what was found before.
- A video that is only a suggestion or a "wrong song" found by *Find another Upload* is not "known". Importing a
  suggestion makes it that song's video; a "wrong song" becomes a song of its own.
- A video you removed on YouTube leaves the untracked list. A song already in the library stays in its playlist.
- *Delete Song* (Library) keeps the file: the file, and the video in a YouTube playlist, are untracked then.
- **Which videos are untracked is decided when the list is shown** (`untracked.listed`), from the kept videos: no song
  has it, or its song isn't in the LibSync playlist of that YouTube playlist. So a song you remove from a playlist is
  listed at once, without asking YouTube, and stays listed while its video is in the YouTube playlist.

## The list
| Note | Meaning |
|---|---|
| none | New. |
| The missing file of … | The file's link is the video of a song whose file is missing: importing makes it that song's file. |
| Not imported: this song already has a file | The same video. It can't be imported and isn't counted. |
| In your library, but not in this playlist | You removed the song from the LibSync playlist. *Add back* only puts it back into the playlist. |
| Found before as another upload of … | Importing makes the video that song's video. |
| Maybe you already have it | A song with the same title and variant and an artist in common. Importing makes a second song. |

Importing puts a song into the ticked playlists and the one typed in (made if there is none with that name). A video
also goes into the playlist it is in on YouTube. Then it goes on like any import: database check, playlist files.

## Deleting
*Delete* on an untracked song, or *Delete selected*, asks first and says what happens (`job_delete_untracked`):
- **A video** is removed from the YouTube playlists it is listed for, with your YouTube account (below). The video itself
  and the song in your library, if there is one, stay. YouTube has no undo. If YouTube refuses one (not your playlist,
  quota used up), the other videos aren't tried.
- **A file** goes to the Recycle Bin (`recycle.py`; a drive without one deletes it for good), and folders left empty
  are removed. Not if the file was changed since the check, or belongs to a song by now.

## Importing files
- With no playlist ticked or typed in, importing new songs from files asks first (both places on the Import page).
- Files you pick are sent to LibSync one by one (`/import/upload`, kept in `local_dir()/staging/import`) and then
  moved into the library: your originals stay. A folder's name is suggested as the playlist. A file already in the
  library folder is renamed and tagged where it is.
- **The file names its video** (the `SOURCE_ID` tag, a YouTube address in a comment, or yt-dlp's file name
  `Title [id]`, if YouTube confirms that id): it is the song of that video, with names and cover as from a playlist.
  If the video is gone or YouTube can't be asked, the link is kept and the names come from the tags.
- **No video:** names from the title, artist, album and genre tags, else from the file name ("Artist - Title"); the
  year and the picture in the file are kept. The Video state is "No video": *Find another Upload* can find one. What
  the file said stays in `Track.file_tags`: names go back to it as they do to a video's title
  (`naming.detect_tags`).
- A file that LibSync doesn't know is never overwritten: a song that would get its name gets " [id]" added.

## The same song twice
Certain: the same video (one video is one song, enforced by the database). Everything else is only pointed out (see
"Maybe you already have it", and the result of a file import); nothing is joined or deleted.

## Your YouTube account (optional)
Settings → This computer → YouTube playlists; `sources/youtube_account.py`. Needed only to *change* playlists on
YouTube, which only *Delete* on untracked videos does. Settings show the channel and which imported playlists it owns.
- You register your own Google app (the steps are in Settings). Two ways:
  - Google's [Personal mode](https://support.google.com/cloud/answer/15544987#personal-mode-onboarding): only the Google
    account that made it can use it, no verification, no warning page, and the sign-in doesn't run out after 7 days.
    Any other account gets "403 client_user_mismatch", also a channel that is a Brand Account of the same person.
  - An External app: for a channel that is a Brand Account. In "Testing", the account that manages the channel must be a test
    user (else "403 access_denied"), and every sign-in ends after 7 days. Published ("In production") there is no such limit.
    Verification isn't needed, but a warning page comes first. Google may only allow publishing with a home page and a
    privacy policy on the Branding page ([PRIVACY.md](../PRIVACY.md)); it doesn't say so, and some people can't publish at all
    (as of December 2026). A Personal mode project can't be changed into an External one.
- Sign-in: OAuth for desktop apps in your browser (Google refuses app windows), with PKCE and a one-time `state`;
  Google answers to `http://127.0.0.1:8765/app/youtube/callback`.
- The client ID and secret are in this computer's `settings.json`, the refresh token in
  `local_dir()/youtube-account.json`: never in the library folder. *Sign out* deletes it and revokes it at Google.
