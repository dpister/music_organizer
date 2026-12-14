"""What a YouTube video was, after it is gone: the Internet Archive's Wayback Machine.

Used only for a video LibSync never saw alive (dead before the import, so there is no snapshot): the saved copies of
its watch page give the title, the channel, the length and the description. Sends only the video's address.
"""
from __future__ import annotations

import html
import json
import re
import urllib.parse
from typing import Any

from music_organizer.metadata import http

PAGES_TRIED = 10  # saved copies read at most per video (a copy saved after the video died shows no title)

_META = r'<meta\s+(?:name|property)="{}"\s+content="([^"]*)"'


def _first(patterns: list[str], page: str) -> str:
    for pattern in patterns:
        m = re.search(pattern, page)
        if m and m.group(1).strip():
            return m.group(1)
    return ""


def _json_string(value: str) -> str:
    try:
        return json.loads(f'"{value}"')
    except ValueError:
        return value


def parse_watch_page(page: str) -> dict[str, Any]:
    """The video's details from a saved watch page (old and new YouTube layouts). {} if it shows no video."""
    title = html.unescape(_first([_META.format("og:title"), _META.format("title"),
                                  r'<title>([^<]*?)(?:\s*-\s*YouTube)?\s*</title>'], page)).strip()
    if not title or title.lower() in ("youtube", "[deleted video]", "[private video]"):
        return {}
    # The player data is JSON, in some layouts inside a JavaScript string (quotes written as \")
    q = r'\\?"'
    channel = _first([rf'{q}ownerChannelName{q}:{q}([^"\\]*)', rf'{q}author{q}:{q}([^"\\]*)',
                      r'<link itemprop="name" content="([^"]*)"', r'class="yt-user-name[^"]*"[^>]*>([^<]+)<',
                      r'id="watch-username"[^>]*>(?:<[^>]+>)*([^<]+)<'], page)
    length = _first([rf'{q}lengthSeconds{q}:{q}(\d+)', r'length_seconds=(\d+)', r'"length_seconds":\s*"?(\d+)'],
                    page)
    published = _first([rf'{q}publishDate{q}:{q}(\d{{4}}-\d\d-\d\d)', rf'{q}uploadDate{q}:{q}(\d{{4}}-\d\d-\d\d)',
                        r'itemprop="datePublished" content="(\d{4}-\d\d-\d\d)'], page)
    description = _first([_META.format("og:description"), _META.format("description")], page)
    return {
        "title": title,
        "channel": html.unescape(_json_string(channel)).strip(),
        "duration": float(length) if length else None,
        "description": html.unescape(description).strip(),
        "upload_date": published.replace("-", ""),
    }


def saved_copies(video_id: str) -> list[str]:
    """Timestamps of the saved copies of the video's watch page that loaded (newest first)."""
    query = urllib.parse.urlencode({"url": f"youtube.com/watch?v={video_id}", "output": "json",
                                    "filter": "statuscode:200", "collapse": "digest"})
    rows = http.get_json(f"https://web.archive.org/cdx/search/cdx?{query}", "archive")
    return [row[1] for row in reversed(rows[1:]) if len(row) > 1]  # the first row names the columns


def _read_copy(video_id: str, stamp: str) -> dict[str, Any]:
    url = f"https://web.archive.org/web/{stamp}id_/https://www.youtube.com/watch?v={video_id}"
    page = http.get_bytes(url, "archive", accept="text/html").decode("utf-8", "replace")
    found = parse_watch_page(page)
    if found:
        found["archived"] = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}"
    return found


def lookup(video_id: str) -> dict[str, Any]:
    """What the Wayback Machine knows about a video: title, channel, duration, description and `archived`
    (the date of the saved copy, YYYY-MM-DD). {} if no saved copy shows it.

    Copies saved while the video was online show it, the ones saved after it died don't. So: the oldest copy first,
    then a binary search for the newest copy that still shows the video (its last title): about log2(copies)
    reads, at most PAGES_TRIED."""
    copies = saved_copies(video_id)  # newest first
    if not copies:
        return {}
    best = _read_copy(video_id, copies[-1])
    if not best:  # the oldest copy doesn't show it either: one more try in the middle, then give up
        return _read_copy(video_id, copies[len(copies) // 2]) if len(copies) > 2 else {}
    newest_dead, oldest_alive = -1, len(copies) - 1  # copies[i] for i <= newest_dead: no video shown
    reads = 1
    while oldest_alive - newest_dead > 1 and reads < PAGES_TRIED:
        mid = (newest_dead + oldest_alive) // 2
        found = _read_copy(video_id, copies[mid])
        reads += 1
        if found:
            best, oldest_alive = found, mid
        else:
            newest_dead = mid
    return best
