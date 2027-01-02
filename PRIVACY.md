# LibSync: privacy policy

LibSync runs on your own computer. There is no LibSync server: its developer doesn't receive, see or store any of your data.

## Your Google / YouTube account
Signing in is optional. You do it with a Google app that you registered yourself.
- **What LibSync asks Google for:** permission to manage your YouTube account (`https://www.googleapis.com/auth/youtube`).
  Google has no smaller permission that can change playlists.
- **What it does with it:** it reads the name of your channel and which of your imported playlists belong to it (when you sign in
  or open the settings, once a day, after a playlist is imported or linked, and before it changes your playlists), checks after 7 days whether the sign-in still works, reads the entries of your
  imported playlists, reads whether the videos of your songs are still available (deleted, private, age-restricted or
  blocked in your country; once a day), removes a video from a playlist when you click Delete and confirm it, puts another video in the
  place of a song's old one when you click "Replace Video on YouTube", and adds or removes a song's video when you add, remove
  or delete the song, mark it as local only or remove that mark, and choose in the confirmation window that YouTube changes too, or when you undo such a change and
  tick "Also undo on YouTube". When you merge two songs and tick "Also on YouTube", it puts the kept song's video in
  the place of the other song's in your playlists, and removes the other song's video. Nothing else is changed.
- **What is stored:** the sign-in (a refresh token, encrypted by Windows so that only your Windows account on this computer can read it), when you signed in, when it ends (if Google says so) and whether it lasts longer than 7 days, the name and id of
  your channel, and the ids of your imported playlists with whether they belong to it, in
  LibSync's folder on your computer (`%LOCALAPPDATA%\LibSync`). In a song's History, in your library: which video LibSync
  added to or removed from which of your playlists, and at which position, so that you can undo it. LibSync never sees
  your password.
- **Who gets it:** nobody. It is only sent to Google itself, never sold, shared or used for advertising.
- **Taking it back:** "Sign out" in LibSync's settings deletes the sign-in and tells Google that it is no longer valid. You can
  also remove the access at https://myaccount.google.com/connections.

LibSync's use of information received from Google APIs adheres to the
[Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy), including the
Limited Use requirements. LibSync uses the YouTube API Services: the
[YouTube Terms of Service](https://www.youtube.com/t/terms) and the [Google Privacy Policy](https://policies.google.com/privacy)
apply.

## Other online services
To find names and covers, LibSync asks public music and anime databases about song titles, artists, lengths and sound
fingerprints. Which services, and what is sent to each: [docs/apis.md](docs/apis.md).

## Questions
Open an issue: https://github.com/dpister/music_organizer/issues
