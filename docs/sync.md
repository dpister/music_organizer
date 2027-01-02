# Library folder and YouTube playlists: untracked songs, imports

What belongs to one song, and the database decides what is right:

| Thing | Where |
|---|---|
| The song's video | `Track.preferred_source_id` → `Source` |
| The video in the YouTube playlist | `Playlist.origin_url`, read with yt-dlp |
| The link and the rest in the file | `SOURCE_ID` and `LIBSYNC` tags ([files.md](files.md#what-is-written-into-a-file)) |
| The file | `AudioFile.path` |

Code: `services/untracked.py`, `importers/youtube_playlist.py`, `importers/files.py`, `templates/_untracked.html`.

## When it is compared
- **Importing a playlist** (Import page): everything new is imported, then checked and exported like any import.
- **Check now** (`app.job_check_untracked`): library folder, then every imported playlist. Imports nothing.
- **Automatically** (`app.auto_check`, quiet, not in the jobs panel): at app start and whenever the Import page opens:
  the folder, and each playlist last read more than 6 h ago (`untracked.CHECK_AGAIN`).
- The number at "Import" in the navigation bar: importable untracked songs (a video and its file count once)
  and videos of local only songs still in a YouTube playlist.

## What a check does
- **Library folder** (`check_files`, reads the disk only): every audio file (`tagger.AUDIO_EXTENSIONS`) no song has is listed; hidden folders
  (`.libsync`, `.stversions`) and unreadable files are skipped; tags are re-read only when size or time changed. A song's
  file whose link or `LIBSYNC` tag differs from the database is rewritten (`refresh_tags`): the database wins.
- **Playlists** (`check_playlists`, one listing each): the videos found are kept as `Untracked` rows (also of known
  songs). A known video's state follows the listing (gone, or back). No connection or no clear answer: nothing changes.
- **Every video, signed in** (`videos.check_with_account`): once a day in the automatic check, always on *Check now*
  ([sources.md](sources.md#how-a-video-is-checked)).
- **Invalid link** (YouTube says "does not exist" for a private and a deleted playlist; `Playlist.gone`): it is a local
  playlist (`Playlist.only_here`), like one without a link: no mismatch, no YouTube steps, its untracked videos leave the
  list ([labels](states.md#local-playlists)). The link stays and is read again at every check: readable again, all is as before.
  A red *Invalid link* on the Playlists page and the playlist. No answer (no connection) is not an invalid link.
- **Changing a playlist's link** (its page, `untracked.change_link`): what the old one had is forgotten, the new one is
  read at once; nothing imported, nothing changed on YouTube. Empty: a local playlist; links are unique.
- A suggestion or a wrong song found by *Find another source* is not "known": importing a suggestion makes it that
  song's video; a wrong song becomes a song of its own.

**Which videos are untracked is decided when the list is shown** (`untracked.listed`): no song has it, its song isn't
in the matching LibSync playlist, is local only, or uses another video now. So a song you remove from a playlist is listed at
once and stays listed while its video is in the YouTube playlist. A video you removed on YouTube leaves the list. What
you keep in *Delete Song* is untracked afterwards.

## The list
- A video is listed once, with all its YouTube playlists; importing puts it into all of them. Two sources of one song
  are two videos.
- A video and the file that names it (link in its tags, or one of the song's other sources) are listed under Videos and
  Files but are one song: importing either imports both (`untracked.songs_of`), file first, so a gone video gets its
  names from the file. Not for a song you took out of the playlist. *Delete* is only for the one you chose.

| Note | Meaning |
|---|---|
| none | New. |
| The missing file of … | Its link is the video of a song whose file is missing: importing makes it that song's file. |
| Not imported: this song already has a file | Same video; not importable, not counted. |
| In your library, but not in this playlist | Removed from the LibSync playlist. *Add back* only restores that. |
| Still in the YouTube playlist, but this song has another video now | Replaced locally. Not importable: *Delete* removes it from YouTube, *Replace Video on YouTube* swaps it. |
| Still in the YouTube playlist, but this song is marked as local only | Counted, but not importable: *Delete* removes it from YouTube. |
| Still in the YouTube playlist: its song was merged into … | A source of a merged song; the song uses another video. Not importable, like the row above ([duplicates.md](duplicates.md#youtube-also-on-youtube-youtubetrue)). |
| Found before as another source of … | Importing makes it that song's video. |
| Maybe you already have it | A song with the same title, version and a shared artist; importing makes a second song. |

Importing puts a song into the ticked playlists and the one typed in (created if needed); a video also into the
playlist it is in on YouTube. "May be in the library twice" (`untracked.same_names`) is said by the search that follows,
when the songs have their names. With nothing ticked or typed, importing files asks first.
A typed name (or the folder's) that a playlist has already asks too (`import.html`: `askSameName`): into a new playlist,
"name (2)" (`library.free_playlist_name`, `same_name=new`), or into the existing one.

## Deleting (`app.job_delete_untracked`, asks first)
- **A video:** removed from its YouTube playlists ([youtube-account.md](youtube-account.md)); the video itself and any
  library song stay.
- **A file** (`untracked.delete_file`): to the Recycle Bin (`recycle.py`; a drive without one deletes for good), empty
  folders removed. Not if it changed since the check or belongs to a song by now.

## Importing files
`importers/files.py`.
- Picked files are uploaded one by one (`/import/upload`, kept in `local_dir()\staging\import`) and moved into the
  library: your originals stay. A folder's name is suggested as the playlist. A file already in the library folder is
  renamed and tagged in place.
- **Types:** mp3 and opus stay what they are; flac, wav, aiff, m4a, aac, ogg and wma are converted to the library's [file type](files.md#file-types). Their tags
  (names, cover, link, `LIBSYNC`; a wav's `LIST INFO` too) are read from the file as it was given. A file ffmpeg can't read, or only in part, isn't imported.
  Converted from the library folder, the old file goes to the Recycle Bin once the song is saved (open in a player: it stays and is listed again).
- With *Normalize* on, imported files are [normalized](files.md#normalizing).
- **The warning** (`import.html`: `conversion`; only if something is converted, also inside the other questions): how many songs may lose quality and,
  for files in the library folder, the Recycle Bin.
- **The file names its video** (`SOURCE_ID`, a YouTube address in a comment, or yt-dlp's `Title [id]` if YouTube
  confirms the id): the song of that video, names and cover as from a playlist. Video gone or YouTube unreachable: the
  link is kept, names from the tags; not reached: [*Couldn't verify*](states.md#video), the next search reads the video first
  ([matching.md](matching.md#order-of-a-search)). Only an id in the file's name and YouTube doesn't respond: not imported
  (`VideoNotChecked`, listed as failed), as it may be no id ("[Remastered2]"). Also goes into playlists whose YouTube playlist has the video.
- **No Video:** names from title, artist, album, genre tags, else the file name ("Artist - Title"); year and embedded
  picture kept (*File Cover*); Video "No Video" (*Find another source* can find one). The tags stay in `Track.file_tags`
  ([naming.md](naming.md#a-song-without-a-video)).
