# 2026-12-01 — dry run of the new rules (M1–M11, N1–N7)

All 183 songs of the anime playlist checked again on a copy of the library, every check starting from the video
(M1). Your earlier unlocked edits counted as hints.

Result: 116 matched and green, 4 matched but orange, 28 not found, 21 doubts. 12 couldn't be checked because
every database was unreachable at the end; they were checked again afterwards. 11 titles and 2 artists are
still only in Japanese script (those are orange).

Fixed compared to [the first run](2026-12-01-anime-playlist.md): GAME OVER (KonranP, admk, GUMI), Tetoris
(Hiiragi Magnetite, Kasane Teto), Bad Apple (the cover is only a doubt now), SAISAKI, Lagtrain and Lost Umbrella
(store titles, with Kaai Yuki), Usseewa, the Parasyte songs (one name: "Parasyte: The Maxim"), Pop Team Epic
(both songs), Camellia/Nanahira (NANI THE FUCK!!, Bassdrop Freaks, STAND UP!), Lost One's Weeping, the "Insert
Song" labels.

Still wrong or open:

| Song | Result | Cause |
|---|---|---|
| Snow Halation - µ's | Title and artist swapped, doubt | The video is 33 s longer than Deezer's entry (intro), so the normal search gives a length doubt and the swapped search never runs. |
| Petals, Cruel Clocks | Not found | The videos name no artist; the channel isn't credited by the database (M3). Fingerprint: no confident recording. |
| STAND UP! | Doubt | Found, but the entry doesn't fit (see the song's note). |
| Miku (Anamanaguchi) | No anime | AnisongDB returns nothing for "Miku" / "Anamanaguchi" today. |
| すぱそにっ❤ | Title "Supasoni", no anime | The store's title; AnisongDB's "Super Soni♥" still isn't found. |
| Don't lose your way (Kill la Kill) | Artist "Kill La Kill (Ruyko's theme)" | Parser. |
| Speak (migi's theme) | Not found | No database has this soundtrack piece under that name. |
| GAME OVER | Artist "admk" credited | MusicBrainz credits admk next to KonranP; not checked whether that's right. |

Update after the review (same day, see [2026-12-01-review.md](2026-12-01-review.md)): Petals, STAND UP!, Speak
(Ken Arai) and Don't lose your way's parse are fixed. Still open: Snow Halation (swapped, doubt), Cruel Clocks
(doubt), すぱそにっ❤ and Miku (no anime), GAME OVER (admk unverified).

Decided 2026-12-06: Snow Halation and Cruel Clocks are fine as they come out (Cruel Clocks is obscure, the
filled-in guess is good), すぱそにっ❤ without an anime is fine, and GAME OVER keeps the database's credit (admk).
