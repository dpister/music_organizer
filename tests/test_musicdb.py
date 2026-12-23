"""Reading the music databases' answers (saved in tests/answers, no network)."""
import json
from pathlib import Path

import pytest

from music_organizer.metadata import musicdb

ANSWERS = Path(__file__).parent / "answers"
FETCH_ENTRY = musicdb.fetch_entry  # (conftest stubs it in every test)


@pytest.fixture
def answers(monkeypatch):
    """get_json answers with a saved answer; asked: the (url, provider) of every call."""
    asked: list[tuple[str, str]] = []
    monkeypatch.setattr(musicdb, "fetch_entry", FETCH_ENTRY)

    def serve(name: str):
        def get_json(url, provider, *_a, **_k):
            asked.append((url, provider))
            return json.loads((ANSWERS / name).read_text(encoding="utf-8")) if name.endswith(".json") else json.loads(name)
        monkeypatch.setattr(musicdb, "get_json", get_json)
        return asked
    return serve


def test_deezer_search(answers):
    asked = answers("deezer_search.json")
    found = musicdb.deezer_search("Gurenge", "LiSA")
    assert asked[0][1] == "deezer" and "q=LiSA+Gurenge" in asked[0][0]
    first, second = found
    assert (first.provider, first.id, first.title, first.artist, first.artists, first.duration, first.album) == (
        "Deezer", "deezer:1074645432", "Gurenge", "LiSA", ["LiSA"], 239.0, "Gurenge")
    assert first.cover_url.endswith("1000x1000.jpg")  # the largest cover
    # no length, no album: nothing made up; the link is built from the id
    assert (second.duration, second.album, second.cover_url, second.url) == (
        None, "", "", "https://www.deezer.com/track/555")


def test_musicbrainz_search_romanizes_and_keeps_voice_actors_apart(answers):
    asked = answers("musicbrainz_search.json")
    found = musicdb.musicbrainz_search("不可思議のカルテ", "")
    song, lemon = found
    assert asked[0][1] == "musicbrainz" and "recording%3A%22" in asked[0][0] and "artist" not in asked[0][0]
    assert song.id == "musicbrainz:0b1e8a5a-77c1-4c63-9e70-4b3c3e1a0b11" and song.duration == 263.0
    assert song.artist == "桜島麻衣 (CV: 瀬戸麻沙美)"  # the credit as written
    assert (song.artists, song.native_artists) == (["Mai Sakurajima"], ["桜島麻衣"])  # the character sings it
    assert song.performers == ["Asami Seto", "瀬戸麻沙美"]  # her voice actress: for the anime search
    assert song.year == "2018" and song.album == "不可思議のカルテ"  # the earliest release's year
    assert song.cover_url == "https://coverartarchive.org/release-group/rg1/front-500"
    assert lemon.artists == ["Kenshi Yonezu"] and lemon.duration is None and lemon.year == ""
    assert lemon.cover_url == "https://coverartarchive.org/release/r3/front-500"  # no release group: the release
    assert len(found) == 2


def test_itunes_search_keeps_songs_only(answers):
    asked = answers("itunes_search.json")
    found = musicdb.itunes_japan_search("Gurenge", "LiSA")
    assert "country=JP" in asked[0][0] and asked[0][1] == "itunes"
    assert [c.id for c in found] == ["itunes:1459508076", "itunes:3"]  # not the music video
    gurenge, duet = found
    assert (gurenge.provider, gurenge.year, gurenge.duration, gurenge.album) == ("iTunes JP", "2019", 239.0, "Gurenge - EP")
    assert gurenge.cover_url.endswith("1000x1000bb.jpg")
    assert duet.artists == ["Singer A", "Singer B"]  # iTunes joins artists with '&'


def test_fetch_entry_reads_each_database(answers):
    deezer = json.loads((ANSWERS / "deezer_search.json").read_text(encoding="utf-8"))["data"][0]
    asked = answers(json.dumps(deezer))
    assert musicdb.fetch_entry("deezer:1074645432").title == "Gurenge"
    assert asked[-1][0] == "https://api.deezer.com/track/1074645432"
    recording = json.loads((ANSWERS / "musicbrainz_search.json").read_text(encoding="utf-8"))["recordings"][1]
    answers(json.dumps(recording))
    assert musicdb.fetch_entry("musicbrainz:1c2d3e4f-0000-4000-8000-000000000002").artists == ["Kenshi Yonezu"]
    answers("itunes_search.json")
    assert musicdb.fetch_entry("itunes:1459508076", "JP").provider == "iTunes JP"
    assert "lookup?id=1459508076&country=JP" in asked[-1][0]


def test_fetch_entry_of_an_entry_the_database_doesnt_have(answers):
    answers('{"error": {"type": "DataException", "message": "no data", "code": 800}}')
    assert musicdb.fetch_entry("deezer:1") is None
    answers('{"error": "Not Found"}')
    assert musicdb.fetch_entry("musicbrainz:0b1e8a5a-77c1-4c63-9e70-4b3c3e1a0b11") is None
    answers('{"resultCount": 0, "results": []}')
    assert musicdb.fetch_entry("itunes:1") is None
    assert musicdb.fetch_entry("anisongdb:1") is None
