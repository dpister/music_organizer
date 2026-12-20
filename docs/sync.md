# Files, library and YouTube playlists: what belongs together

Four things belong to one song, and the database says what is right:

| Thing | Where |
|---|---|
| The song and its video | `Track.preferred_source_id` → `Source` (the database) |
| The video in the YouTube playlist | `Playlist.origin_url`, read with yt-dlp (no sign-in for public and unlisted playlists) |
| The link in the file | the `SOURCE_ID` tag (`youtube:<id>`) and the comment, written by `library.sync_track_file` |
| What else LibSync notes in the file | the `LIBSYNC` tag ([below](#what-is-written-into-a-file)) |
| The file | `AudioFile.path` |

Code: `services/untracked.py` (checks, list), `importers/files.py` (importing files),
`importers/youtube_playlist.py` (importing videos), `templates/_untracked.html`.

## When something is compared
- **Importing a playlist** (Import page): it is read and everything new in it is imported.
- **Check now** (Import page, `job_check_untracked`): the library folder, then every imported playlist. It imports
  nothing: what is missing in the library is listed under *Untracked songs*.
- **On its own** (`app.auto_check`), at app start and whenever the Import page opens: the library folder, and each
  playlist last read more than 6 hours ago (`untracked.CHECK_AGAIN`). It isn't shown in the jobs panel.

The number at "Import" in the navigation bar is how many untracked songs can be imported (a video and its file are one).

## What a check does
- **Library folder** (`check_files`, only reads the disk): every mp3, m4a and opus file that no song has is listed.
  Hidden folders (`.libsync`, Syncthing's `.stversions`) are left out, and so are files that can't be read as audio.
  The tags of a listed file are read again only when its size or time changed.
  A song's file whose link or `LIBSYNC` tag isn't what the database says is written again (`refresh_tags`): the database
  wins. So the first check after an update rewrites files that don't have the tag yet.
- **YouTube playlists** (`check_playlists`, one listing per playlist): the videos it has now are kept (`Untracked`
  rows, also of known songs). A known video gets its state from the listing: gone, or back. A listing never shows blocks or age limits (*Check Video* does).
  No connection or no clear answer: what was found before stays.
- **A private or deleted playlist** (YouTube says "The playlist does not exist" for both; `Playlist.gone`) counts as
  empty: its songs stay in LibSync and say *Not in playlist*, its untracked videos leave the list. The library, the Playlists page and the
  playlist say so until it can be read again. Your own private playlists are read with the YouTube cookies.
- **The link of a playlist** can be changed on its page (`untracked.change_link`): it moved to another account, or you use
  a copy. What the old one had is forgotten and the new one is read at once. Nothing is imported and nothing changes on
  YouTube. An empty link makes it a playlist only in LibSync; two playlists can't have the same one.
- A video that is only a suggestion or a "wrong song" found by *Find another Upload* is not "known". Importing a
  suggestion makes it that song's video; a "wrong song" becomes a song of its own.
- A video you removed on YouTube leaves the untracked list. A song already in the library stays in its playlist; its
  Video says *Not in playlist*. The other way round (the song removed only in LibSync) it says *Still in playlist*.
- What you keep in *Delete Song* (the file, the video in a YouTube playlist) is untracked then.
- **Which videos are untracked is decided when the list is shown** (`untracked.listed`), from the kept videos: no song
  has it, its song isn't in the LibSync playlist of that YouTube playlist, or its song uses another video now. So a song you remove from a playlist is
  listed at once, without asking YouTube, and stays listed while its video is in the YouTube playlist.

## The list
- **A video is listed once**, with all the YouTube playlists it is in; importing it puts it into all of them. Two
  different uploads of one song are two videos: each is listed.
- **A video and the file that names it** (the link in its tags, or one of the song's other uploads) are listed under Videos and under Files, and are one
  song: importing either imports both (`untracked.songs_of`). The file goes first, so a video that is gone gets its names
  from the file. Not the other way round for a song you took out of the playlist: importing its missing file
  doesn't put it back. A file that can't be read stays listed. *Delete* is only for the one you chose.

| Note | Meaning |
|---|---|
| none | New. |
| The missing file of … | The file's link is the video of a song whose file is missing: importing makes it that song's file. |
| Not imported: this song already has a file | The same video. It can't be imported and isn't counted. |
| In your library, but not in this playlist | You removed the song from the LibSync playlist. *Add back* only puts it back into the playlist. |
| Still in the YouTube playlist, but this song has another video now | You replaced the song locally. It can't be imported and isn't counted: *Delete* takes it out of the YouTube playlist, *Replace song on Youtube* (the song's Video menu) swaps it. |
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

## Replacing a video
In the upload window (*Find another Upload*, [song-states.md](song-states.md#video-actions)):
- **Replace song locally** changes only LibSync. The old video becomes an untracked song, the song *Not in playlist*.
- **Replace song on Youtube** (`untracked.replace_on_youtube`) does it in every playlist that the song is in and that
  still has one of its old videos: the new video is added at the old one's position, then the old one is removed, so the
  song is never missing. A playlist that YouTube sorts itself takes no position. Already in it: only the old one is
  removed. Every step is noted at once, without waiting for the next check.
- YouTube refuses everything: nothing changes in LibSync either. It did only a part (one of two playlists, or the old
  video couldn't be removed): the song has its new video, and a message says what is left.

## Adding, removing and deleting songs
Adding a song to a playlist that comes from YouTube, removing it, or *Delete Song* can change the YouTube playlist too,
if you tick it in the confirmation window ([song-states.md](song-states.md#adding-to-and-removing-from-a-playlist)).
One job does it (`app.job_change_youtube`, `untracked.change_on_youtube`): it reads the playlist, changes only what isn't
so yet, and notes every step at once, without waiting for the next check. If YouTube refuses one, the rest of that
playlist isn't tried.

## What is written into a file
Name, artist, series (album), category (genre), year, variant, playlists and cover are ordinary tags. The link
(`SOURCE_ID`, and the address in the comment) is the song's video. The `LIBSYNC` tag (JSON, `services/file_info.py`) has
the rest:
- **The upload the sound came from**, if it isn't the song's video (a replaced video whose file was kept).
- **The song's uploads** with title, channel, length and state: the original video the names come from, replacements,
  merged ones. Not suggestions and wrong songs.
- **The song:** Info, hints, locks, approvals, the database entry, rejected entries, and whose cover it is.

It is written with every change of the file's tags; what changes without them (a lock) at the next check of the library
folder, and before *Delete Song* with *Keep the file*. A song with such a file that is imported again is the song it was;
its database entry isn't searched again. If the library has the song already, the database wins: only uploads it doesn't
know are added. A file with only a link is taken as right: the sound came from that video.

## Importing files
- With no playlist ticked or typed in, importing new songs from files asks first (both places on the Import page).
- Files you pick are sent to LibSync one by one (`/import/upload`, kept in `local_dir()/staging/import`) and then
  moved into the library: your originals stay. A folder's name is suggested as the playlist. A file already in the
  library folder is renamed and tagged where it is.
- **The file names its video** (the `SOURCE_ID` tag, a YouTube address in a comment, or yt-dlp's file name
  `Title [id]`, if YouTube confirms that id): it is the song of that video, with names and cover as from a playlist.
  If the video is gone or YouTube can't be asked, the link is kept and the names come from the tags. A new song also
  goes into the playlists whose YouTube playlist has its video.
- **No video:** names from the title, artist, album and genre tags, else from the file name ("Artist - Title"); the
  year and the picture in the file are kept. The Video state is "No video": *Find another Upload* can find one. What
  the file said stays in `Track.file_tags`: names go back to it as they do to a video's title
  (`naming.detect_tags`).
- A file that LibSync doesn't know is never overwritten: a song that would get its name gets " [id]" added.

## The same song twice
Certain: the same video (one video is one song, enforced by the database). Everything else is only pointed out; nothing
is joined or deleted:
- In the library: [possible duplicates](matching-rules.md#possible-duplicates) (sound, database entry, names).
- Before an import: "Maybe you already have it" (a song of the library has these names) and "Looks like the same song as …
  in this list" (two new entries with the same title, variant and an artist in common: two uploads, or a file that names
  another video).

## Your YouTube account (optional)
Settings → This computer → YouTube playlists; `sources/youtube_account.py`. Needed only to *change* playlists on
YouTube, which only *Delete* on untracked videos, *Replace song on Youtube*, and adding, removing or deleting songs do (if you choose YouTube in
the confirmation window). Settings show the channel and which imported playlists it owns.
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
