"""A service that doesn't answer never costs a song its data (docs/states.md, "Databases unreachable"), and a short
failure is asked again before the service is paused (docs/apis.md, "Failures")."""
from __future__ import annotations

import http.client
import json
import time
import urllib.error
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from conftest import step
from fastapi.testclient import TestClient
from sqlmodel import select
from test_replay import Ctx, _deezer, _found, _jpeg, _song, online  # noqa: F401 - online: a fixture

from music_organizer.config import save_config
from music_organizer.db.models import Action, AudioFile, Source, Track
from music_organizer.metadata import anime, fingerprint, http as net, musicdb
from music_organizer.services import aliases, anime_info, matching, search_log, videos

NOTHING = b'{"data": []}'
DOWN = urllib.error.URLError("no connection")


def _http_error(code):
    return urllib.error.HTTPError("u", code, "x", {}, None)


def _itunes(title, artist):
    data = net.get_json(f"https://itunes.test/search?term={title}|{artist}", "itunes")
    return [musicdb.DbCandidate("iTunes", f"itunes:{d['id']}", "u", d["title"], d["artist"], d.get("length", 236.0))
            for d in data.get("data", [])]


@pytest.fixture
def two(env, session, online, monkeypatch):  # noqa: F811
    """Deezer and iTunes, both finding nothing; the answers to change."""
    _calls, answers, _hooks = online
    save_config(replace(env, music_db_lookup=True))
    monkeypatch.setattr(musicdb, "PROVIDERS", [_deezer, _itunes])
    monkeypatch.setattr(musicdb, "SERVICE_OF", {_deezer: "deezer", _itunes: "itunes"})
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    answers["deezer"] = answers["itunes"] = NOTHING
    return answers


def _matched(session, **more):
    """A song with an entry of Deezer: its names, year and cover came from it."""
    t = _song(session)
    values = {"year": "2019", "db_status": "matched", "db_source": "Deezer", "db_id": "deezer:1", "db_url": "u",
              "db_cover_url": "https://img.test/c.jpg", "cover_source": "database", "cover_path": "covers/1.jpg",
              "data_status": "confident", **more}
    for f, v in values.items():
        setattr(t, f, v)
    session.add(t)
    session.commit()
    return t


def _columns(session, song_id):
    session.expire_all()
    t = session.get(Track, song_id)
    return {f: getattr(t, f) for f in Track.model_fields}


def _search(session, song_id):
    """(columns before, columns after, the job's message) of a search."""
    from music_organizer.app import job_check_db
    before = _columns(session, song_id)
    message = job_check_db(Ctx(), [song_id])
    return before, _columns(session, song_id), message


def _open(before, after):
    """The open steps, after making sure that nothing else changed."""
    assert {**after, "incomplete": None} == {**before, "incomplete": None}
    return after["incomplete"]["open"]


# ---------------- the entry stays ----------------

def test_the_entrys_service_is_down_and_the_others_find_nothing(two, session):
    t = _matched(session)
    two["deezer"] = DOWN
    before, after, message = _search(session, t.id)
    assert _open(before, after) == ["entry"]
    assert "0 not found" in message and "Incomplete: 1 " in message
    assert not session.exec(select(Action).where(Action.track_id == t.id)).all()  # nothing changed: no History entry


def test_offline_with_a_kept_answer(two, session):
    """Everything is down, but one service's "nothing found" is kept from another search: not an answer of all."""
    t = _matched(session)
    _itunes("Gurenge", "LiSA")
    two["deezer"] = two["itunes"] = DOWN
    before, after, _message = _search(session, t.id)
    assert _open(before, after) == ["entry"]


def test_a_new_doubt_does_not_replace_the_entry(two, session):
    t = _matched(session)
    two["deezer"] = DOWN
    two["itunes"] = json.dumps({"data": [{"id": 9, "title": "Gurenge", "artist": "LiSA", "length": 89}]}).encode()
    before, after, _message = _search(session, t.id)
    assert _open(before, after) == ["entry"]


def test_an_edited_song_still_waits_for_its_search(two, session):
    t = _matched(session, db_dirty=True, db_edited=True)
    two["deezer"] = DOWN
    _before, after, _message = _search(session, t.id)
    assert after["db_id"] == "deezer:1" and after["db_dirty"] and after["db_edited"]


@pytest.mark.parametrize("error, kept", [
    (net.ProviderDown("acoustid"), True),
    (TimeoutError("timed out"), True),
    (RuntimeError("AcoustID: invalid API key"), False),  # an answer: waiting for another one is no use
])
def test_an_entry_found_by_its_sound_stays_while_acoustid_is_down(two, env, session, monkeypatch, error, kept):
    save_config(replace(env, music_db_lookup=True, acoustid_api_key="key"))
    monkeypatch.setattr(matching, "file_exists", lambda cfg, f: True)
    monkeypatch.setattr(matching, "redetect_cover", lambda *a, **k: "youtube")
    monkeypatch.setattr(fingerprint, "fpcalc_path", lambda configured="": "fpcalc")

    def lookup(key, duration, fp):
        raise error
    lookup.__module__, lookup.__qualname__ = "fingerprint", "lookup"
    monkeypatch.setattr(fingerprint, "lookup", lookup)
    t = _matched(session)
    session.add(AudioFile(track_id=t.id, path="x.mp3", fingerprint="237:AQAA"))
    session.commit()
    _before, after, _message = _search(session, t.id)
    assert (after["db_id"] == "deezer:1") is kept


# ---------------- what a search still changes ----------------

def test_all_answered_and_nothing_found_takes_the_entry(two, session):
    t = _matched(session)
    _before, after, message = _search(session, t.id)
    assert (after["db_status"], after["db_id"]) == ("not_found", "") and "1 not found" in message
    assert after["incomplete"] == {} and "Incomplete" not in message


def test_a_match_of_another_service_counts(two, session):
    t = _matched(session)
    two["deezer"], two["itunes"] = DOWN, _found()
    _before, after, _message = _search(session, t.id)
    assert (after["db_status"], after["db_id"], after["incomplete"]) == ("matched", "itunes:1", {})


def test_a_song_without_an_entry_is_incomplete_until_all_answered(two, session):
    t = _song(session)
    two["deezer"] = DOWN
    _before, after, _message = _search(session, t.id)
    assert after["db_status"] == "not_found" and after["incomplete"]["open"] == ["entry"]
    log = {(r["step"], r["service"]): (r["ok"], r["error"]) for r in after["incomplete"]["log"]}
    assert log[("entry", "itunes")] == (True, "")
    assert log[("entry", "deezer")][0] is False and "no connection" in log[("entry", "deezer")][1]
    assert search_log.message(after["incomplete"]) == "Incomplete search: Deezer did not respond"
    net.reset()
    two["deezer"] = NOTHING
    _before, after, _message = _search(session, t.id)
    assert after["db_status"] == "not_found" and after["incomplete"] == {}


def test_everything_down_counts_the_services(two, session):
    t = _song(session)
    two["deezer"] = two["itunes"] = DOWN
    _before, after, message = _search(session, t.id)
    assert after["db_status"] == "unavailable" and "Incomplete: 1 " in message
    assert search_log.message(after["incomplete"]) == "Incomplete search: 2 services did not respond"


def test_an_error_that_is_an_answer_is_not_an_outage(two, session):
    t = _song(session)
    two["deezer"] = _http_error(404)
    assert _search(session, t.id)[1]["incomplete"] == {}


@pytest.mark.parametrize("change", ["remove_entry", "mark_not_found"])
def test_your_decision_about_the_entry_ends_it(two, session, change, monkeypatch):
    monkeypatch.setattr(matching, "redetect_cover", lambda *a, **k: "youtube")
    t = _matched(session, incomplete={"open": ["entry"], "log": []})
    getattr(matching, change)(session, t)
    assert t.incomplete == {}


# ---------------- the anime ----------------

@pytest.fixture
def anime_song(two, env, session, monkeypatch):
    """A song iTunes knows, from the video "Demon Slayer Opening 1"; the anime databases go through http.py."""
    save_config(replace(env, music_db_lookup=True, anime_lookup=True))
    monkeypatch.setattr(anime, "THEME_PROVIDERS", ())
    for fn in (anime._anisong_cached, anime._anilist_search, anime._anilist_media, anime._anilist_knows):
        fn.cache_clear()
    two["itunes"] = _found()
    two["anisongdb"], two["anilist"] = b"[]", b"{}"
    yield _song(session, video="Kimetsu no Yaiba Opening 1 - Gurenge by LiSA")
    for fn in (anime._anisong_cached, anime._anilist_search, anime._anilist_media, anime._anilist_knows):
        fn.cache_clear()


def test_the_anime_stays_open_while_its_database_is_down(two, session, anime_song):
    two["anisongdb"] = DOWN
    _before, after, _message = _search(session, anime_song.id)
    assert (after["db_status"], after["db_id"], after["category"]) == ("matched", "itunes:1", "Anime")
    assert after["incomplete"]["open"] == ["anime"]
    assert search_log.message(after["incomplete"]) == "Incomplete search: AnisongDB did not respond"
    assert all(r["verified"] for r in after["incomplete"]["log"] if r["step"] == "anime")  # the entry's names


def test_the_anime_databases_answered(two, session, anime_song):
    _before, after, _message = _search(session, anime_song.id)
    assert after["db_status"] == "matched" and after["incomplete"] == {}


def test_the_theme_the_video_led_to_is_the_song_of_the_entry(two, session, anime_song, monkeypatch):
    """AnisongDB is down, but AnimeThemes named this very song: the anime is right."""
    two["anisongdb"] = DOWN
    themes = [anime.ThemeInfo(series="Kimetsu no Yaiba", song_title="Gurenge", artist="LiSA", kind="OP", number=1,
                              provider="AnimeThemes")]
    monkeypatch.setattr(anime, "THEME_PROVIDERS", (lambda query: ("Kimetsu no Yaiba", tuple(themes)),))
    _before, after, _message = _search(session, anime_song.id)
    assert after["db_id"] == "itunes:1" and after["incomplete"] == {}


def test_without_a_sure_entry_the_anime_was_a_guess(two, session, anime_song):
    two["deezer"], two["itunes"] = DOWN, NOTHING
    _before, after, _message = _search(session, anime_song.id)
    assert after["incomplete"]["open"] == ["entry", "anime"]
    assert not any(r["verified"] for r in after["incomplete"]["log"])


def test_anilist_is_asked_again_after_an_outage(two, anime_song):
    two["anilist"] = DOWN
    assert anime.anilist_knows("Mikazuki no Koukai") is None
    net.reset()
    two["anilist"] = b"{}"
    assert anime.anilist_knows("Mikazuki no Koukai") is False


def test_an_answer_remembered_since_an_earlier_search_is_in_the_log(two, anime_song):
    anime._anilist_search("x")
    log = net.AskLog()
    with net.asking(log), net.step("anime"):
        anime._anilist_search("x")
    assert list(log.asked) == [("anime", "anilist")] and not log.silent("anime")


# ---------------- the cover ----------------

COVER = "https://img.test/c.jpg"


@pytest.mark.parametrize("images, open_steps", [(DOWN, ["cover"]), (_http_error(503), ["cover"]), (_http_error(404), []),
                                                (b"tiny", []), (_jpeg("red"), [])])
def test_a_cover_that_couldnt_be_asked_for_is_incomplete(two, session, images, open_steps):
    t = _song(session)
    two["deezer"], two["images"] = _found(cover=COVER), images
    _before, after, _message = _search(session, t.id)
    assert after["db_status"] == "matched" and after["incomplete"].get("open", []) == open_steps
    if open_steps:
        assert search_log.message(after["incomplete"]) == "Incomplete search: Cover images did not respond"


def test_the_cover_it_has_already_is_not_missing(two, session):
    t = _matched(session)
    two["deezer"], two["images"] = _found(cover=COVER), DOWN
    assert _search(session, t.id)[1]["incomplete"] == {}


def test_the_thumbnail_in_place_of_a_lost_entry_counts_too(two, session):
    t = _matched(session)
    two["images"] = DOWN
    _before, after, _message = _search(session, t.id)
    assert after["db_status"] == "not_found" and after["incomplete"]["open"] == ["cover"]


@pytest.mark.parametrize("change", ["automatic", "none"])
def test_a_cover_loaded_or_chosen_later_ends_it(two, session, change):
    t = _song(session)
    two["deezer"], two["images"] = _found(cover=COVER), DOWN
    _search(session, t.id)
    two["images"] = _jpeg("red")
    session.expire_all()
    t = session.get(Track, t.id)
    assert t.incomplete["open"] == ["cover"]
    matching.redetect_cover(session, t, force=True) if change == "automatic" else matching.remove_cover(session, t)
    assert t.incomplete == {}


# ---------------- names in Latin letters ----------------

@pytest.fixture
def japanese(two, session, monkeypatch):
    """'夜明けの歌' by '稲葉曇': the entry has only the Japanese names; the lookups for Latin ones go through http.py."""
    musicdb.musicbrainz_artist_latin.cache_clear()
    monkeypatch.setattr(anime_info, "STORE_SEARCHES", lambda title: [(_itunes, title)])
    two["deezer"] = _found("夜明けの歌", "稲葉曇")
    two["musicbrainz"] = b"{}"
    yield _song(session, "夜明けの歌", "稲葉曇", "稲葉曇 - 夜明けの歌")
    musicdb.musicbrainz_artist_latin.cache_clear()


def test_no_latin_name_because_musicbrainz_is_down(two, session, japanese):
    two["musicbrainz"] = DOWN
    _before, after, _message = _search(session, japanese.id)
    assert after["db_status"] == "matched" and after["incomplete"]["open"] == ["latin"]
    assert search_log.message(after["incomplete"]) == "Incomplete search: MusicBrainz did not respond"


def test_no_latin_name_because_nobody_has_one(two, session, japanese):
    assert _search(session, japanese.id)[1]["incomplete"] == {}


def test_a_locked_name_needs_no_latin_one(two, session, japanese):
    two["musicbrainz"] = DOWN
    japanese.locked_fields = ["artist"]
    session.add(japanese)
    session.commit()
    assert _search(session, japanese.id)[1]["incomplete"] == {}


def test_no_latin_title_because_the_store_is_down(two, session, japanese):
    two["itunes"] = DOWN
    aliases.add(session, "artist", "Inabakumori", ["稲葉曇"], "manual")  # (the stores are asked with a Latin artist)
    session.commit()
    _before, after, _message = _search(session, japanese.id)
    assert after["artist"] == "Inabakumori" and after["incomplete"]["open"] == ["latin"]


# ---------------- the unverified fields ----------------

def _why(session, song_id):
    session.expire_all()
    return {f["name"]: f["why"] for f in search_log.unverified_fields(session.get(Track, song_id))}


def test_the_reason_behind_each_unverified_field(two, session, anime_song):
    two["deezer"], two["itunes"] = DOWN, NOTHING
    _search(session, anime_song.id)
    no_entry = ["No database entry found: Deezer did not respond"]
    guess = ["Looked up with an unverified title and artist"]
    assert _why(session, anime_song.id) == {"Title": no_entry, "Artist": no_entry, "Series": guess, "Info": guess,
                                            "Year": no_entry}


def test_the_logs_are_in_the_order_asked(two, session, anime_song):
    two["deezer"], two["itunes"], two["images"] = _found(cover=COVER), NOTHING, _jpeg("red")
    two["anisongdb"] = DOWN
    _search(session, anime_song.id)
    session.expire_all()
    song = session.get(Track, anime_song.id)
    times = [r["at"] for step in search_log.view(song)["steps"] for r in step["rows"]]
    assert len(times) > 3 and times == sorted(times)
    names = [step["name"] for step in search_log.view(song)["steps"]]
    assert names.index("Database entry") < names.index("Cover") < names.index("Anime, opening / ending")


def test_only_the_anime_fields_are_unverified_with_an_entry(two, session, anime_song):
    two["anisongdb"] = DOWN
    _search(session, anime_song.id)
    silent = ["AnisongDB did not respond"]
    assert _why(session, anime_song.id) == {"Series": silent, "Info": silent}


def test_kept_names_and_locked_fields(two, session):
    t = _matched(session, locked_fields=["title"])
    two["deezer"] = two["itunes"] = DOWN
    _search(session, t.id)
    kept = ["Still from the Deezer entry of an earlier search: Deezer and iTunes did not respond"]
    assert _why(session, t.id) == {"Artist": kept, "Year": kept}


def test_a_missing_latin_name_and_cover_as_reasons(two, session, japanese):
    two["musicbrainz"] = DOWN
    two["deezer"], two["images"] = _found("\u591c\u660e\u3051\u306e\u6b4c", "\u7a32\u8449\u66c7", COVER), DOWN
    _search(session, japanese.id)
    assert _why(session, japanese.id) == {
        "Artist": ["No name in Latin letters: MusicBrainz did not respond"],
        "Cover": ["Couldn't be loaded: Cover images did not respond"]}


# ---------------- a video YouTube never said anything about ----------------

@pytest.fixture
def unread(two, session, monkeypatch):
    """A song from a file with a link to its video, imported while YouTube didn't respond: (the song, what YouTube says
    now, the videos asked about)."""
    t = _song(session, title="Track 07", artist="", video="")
    t.file_tags = {"title": "Track 07"}
    session.add(t)
    session.commit()
    says, asked = {"now": None}, []

    def read_video(url, cfg):
        asked.append(url)
        net.note_result("youtube", "" if says["now"] else "no connection")
        return says["now"] or (None, "", "")
    monkeypatch.setattr(videos, "read_video", read_video)
    return t, says, asked


def _video(session, t):
    session.expire_all()
    return session.get(Source, session.get(Track, t.id).preferred_source_id)


def test_a_search_reads_a_video_that_was_never_read(two, session, unread):
    t, says, asked = unread
    says["now"] = ({"title": "LiSA - Gurenge", "channel": "LiSA", "duration": 236, "formats": [1]}, "", "")
    two["deezer"] = _found()
    _before, after, _message = _search(session, t.id)
    assert (after["title"], after["artist"], after["db_status"], after["incomplete"]) == ("Gurenge", "LiSA", "matched", {})
    assert _video(session, t).title == "LiSA - Gurenge" and len(asked) == 1  # (kept when the song runs again)
    _search(session, t.id)
    assert len(asked) == 1


def test_youtube_is_still_silent(two, session, unread):
    from music_organizer.app import app, search_needs
    from music_organizer.config import load_config
    t, _says, asked = unread
    two["deezer"] = _found("Track 07", "Somebody")
    _before, after, message = _search(session, t.id)
    assert after["title"] == "Track 07" and "video" in after["incomplete"]["open"] and "Incomplete: 1 " in message
    assert search_log.message(after["incomplete"]) == "Incomplete search: YouTube did not respond"
    assert "Searched with the names in the file, not the video's: YouTube did not respond" in _why(session, t.id)["Title"]
    assert "youtube" in search_needs([session.get(Track, t.id)], load_config())
    with TestClient(app) as client:
        assert "The video&#39;s title" in client.get(f"/tracks/{t.id}").text
    _search(session, t.id)
    assert len(asked) == 2  # asked again by the next search


def test_a_match_with_the_files_names_stays_incomplete(two, session, unread):
    t, _says, _asked = unread
    t.title, t.artist, t.file_tags = "Gurenge", "LiSA", {"title": "Gurenge", "artist": "LiSA", "duration": 236}
    session.add(t)
    session.commit()
    two["deezer"] = _found()
    _before, after, _message = _search(session, t.id)
    assert after["db_status"] == "matched" and after["incomplete"]["open"] == ["video"]


def test_a_video_that_turns_out_to_be_gone_is_not_asked_again(two, session, unread):
    t, says, asked = unread
    says["now"] = (None, "gone", "Video unavailable")
    _before, after, _message = _search(session, t.id)
    assert after["title"] == "Track 07" and after["incomplete"] == {} and _video(session, t).video_state == "gone"
    _search(session, t.id)
    assert len(asked) == 1


# ---------------- what the pages show ----------------

def test_the_label_its_menu_the_section_and_the_filter(two, session):
    from music_organizer.app import app
    t, fine = _song(session), _matched(session, title="Homura")
    two["deezer"] = DOWN
    _search(session, t.id)
    with TestClient(app) as client:
        row = client.get("/?status=incomplete").text
        assert step("Incomplete") in row and "Incomplete search: Deezer did not respond" in row
        assert f"/tracks/{t.id}#search-logs" in row and f'id="track-{fine.id}"' not in row
        page = client.get(f"/tracks/{t.id}").text
        assert 'id="search-logs"' in page and "Did not respond: no connection" in page
        assert page.index('id="sources"') < page.index('id="search-logs"') < page.index("<h3>History</h3>")
        assert "Unverified fields" in page and "No database entry found: Deezer did not respond" in page
        assert 'id="search-logs"' not in client.get(f"/tracks/{fine.id}").text


@pytest.mark.parametrize("value", [None, [], "x", {"open": "entry"}, {"open": ["entry"], "log": [
    1, {"step": "entry", "service": "deezer", "at": "soon"}, {"step": "?", "service": "x", "at": "2026-12-28T10:00:00"}]}])
def test_a_damaged_tag_cant_break_the_page(value):
    kept = search_log.clean(value)
    assert kept in ({}, {"open": ["entry"], "log": []}) and search_log.message(kept) in ("", "Incomplete search")
    search_log.view(Track(title="A", incomplete=kept))


# ---------------- asked again before the pause ----------------

class _Answer:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b"{}"


@pytest.fixture
def wire(monkeypatch, env):
    """urlopen gives these one after the other (an exception is raised); .asked: how often."""
    net.reset()
    todo: list = []
    asked: list = []

    def urlopen(request, timeout=0, context=None):
        asked.append(request.full_url)
        step = todo.pop(0) if todo else _Answer()
        if isinstance(step, BaseException):
            raise step
        return step
    monkeypatch.setattr(net.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(net, "_limit", lambda provider: net.Limit(0, None, None, "test"))
    monkeypatch.setattr(net.jobs, "sleep", lambda seconds: None)
    yield todo, asked
    net.reset()


@pytest.mark.parametrize("error", [TimeoutError("timed out"), DOWN, ConnectionResetError("reset"),
                                   http.client.IncompleteRead(b""), _http_error(502), _http_error(504)])
def test_a_short_failure_is_asked_again(wire, error):
    todo, asked = wire
    todo[:] = [error, error]
    assert net.get_json("https://deezer.test/x", "deezer") == {}
    assert len(asked) == 3 and not net.is_down("deezer")


def test_vocadb_gets_one_patient_try(wire):
    """It has 35 s: after a timeout it isn't asked again. A lost connection is."""
    todo, asked = wire
    todo[:] = [ConnectionResetError("reset"), TimeoutError("timed out")]
    with pytest.raises(TimeoutError):
        net.get_json("https://vocadb.test/x", "vocadb")
    assert len(asked) == 2 and net.is_down("vocadb")


def test_a_service_that_stays_silent_is_paused(wire):
    todo, asked = wire
    todo[:] = [TimeoutError("timed out")] * 9
    with pytest.raises(TimeoutError):
        net.get_json("https://deezer.test/x", "deezer")
    assert len(asked) == 3 and net.is_down("deezer")
    with pytest.raises(net.ProviderDown):
        net.get_json("https://deezer.test/y", "deezer")
    assert len(asked) == 3


@pytest.mark.parametrize("error", [_http_error(500), _http_error(404)])
def test_other_errors_are_not_asked_again(wire, error):
    todo, asked = wire
    todo[:] = [error]
    with pytest.raises(urllib.error.HTTPError):
        net.get_json("https://deezer.test/x", "deezer")
    assert len(asked) == 1


def test_a_change_on_youtube_is_never_sent_twice(wire):
    """The answer got lost, the change may have been made: sent again, a video would be in the playlist twice."""
    todo, asked = wire
    todo[:] = [TimeoutError("timed out")]
    with pytest.raises(TimeoutError):
        net.get_bytes("https://www.googleapis.com/youtube/v3/playlistItems", "youtube_api", data=b"{}", breaker=False)
    assert len(asked) == 1


def test_vocadb_gets_longer_and_cover_images_load_from_archive_org(env, monkeypatch):
    """VocaDB can take 30 s; the Cover Art Archive forwards to archive.org, whose certificate needs LEGACY_TLS."""
    import ssl
    given = {}

    def opened(request, timeout, provider=""):
        given[provider] = timeout
        return b""
    monkeypatch.setattr(net, "_open", opened)
    for s in ("deezer", "vocadb", "archive"):
        assert net.check(s) is True
    assert given == {"deezer": 8, "vocadb": 35, "archive": 35}
    ctx = net._tls_context("images")
    assert not ctx.verify_flags & ssl.VERIFY_X509_STRICT
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname  # all else is still verified
    assert net._tls_context("deezer") is None


@pytest.mark.parametrize("service, code, body, why, title", [
    ("musicbrainz", 503, b'{"error": "The MusicBrainz web server is currently busy. Please try again later."}',
     "overloaded (HTTP 503)", "MusicBrainz is overloaded"),
    ("deezer", 503, b"", "busy or in maintenance (HTTP 503)", "Deezer is busy or in maintenance"),
    ("anilist", 429, b"", "too many requests (HTTP 429)", "AniList got too many requests"),
    ("deezer", 500, b"", "HTTP 500", "Deezer does not respond")])
def test_why_a_service_refuses(wire, service, code, body, why, title):
    import io
    import urllib.error
    wire[0][:] = [urllib.error.HTTPError("https://x.test", code, "", {}, io.BytesIO(body)) for _ in range(4)]
    with pytest.raises(urllib.error.HTTPError) as e:
        net.get_json("https://x.test/x", service)
    assert net.last_error(service) == why == net.error_words(service, e.value)  # (the body is read only once)
    assert net.problem(net.SERVICES[service].name, why) == title
    with pytest.raises(net.ProviderDown) as paused:
        net.get_json("https://x.test/y", service)
    assert net.problem(net.SERVICES[service].name, net.error_words(service, paused.value)) == title


def test_an_error_body_is_left_to_its_reader(wire):
    """AcoustID and the YouTube Data API explain errors in the body: their code reads it after http."""
    import io
    import urllib.error
    wire[0][:] = [urllib.error.HTTPError("https://x.test", 503, "", {}, io.BytesIO(b"why")) for _ in range(4)]
    with pytest.raises(urllib.error.HTTPError) as e:
        net.get_json("https://x.test/x", "acoustid")
    assert e.value.read() == b"why"


def _ranked():
    import io
    import urllib.error
    return urllib.error.HTTPError("u", 503, "", {}, io.BytesIO(
        b'{"detail":"Song name/artist/composer text search is disabled during ranked time"}'))


def test_ranked_time_turns_off_only_the_song_search(wire, monkeypatch):
    """AnisongDB refuses searches by song while Anime Music Quiz plays ranked; searches by anime go on."""
    todo, asked = wire
    monkeypatch.setattr(net, "_ranked_end", lambda: time.time() + 600)
    by_song, by_anime = {"song_name_search_filter": {"search": "x"}}, {"anime_search_filter": {"search": "x"}}
    todo[:] = [_ranked()]
    with pytest.raises(net.SongSearchOff) as e:
        anime._anisong_request(by_song)
    assert len(asked) == 1 and net.is_outage(e.value)  # not asked again
    assert net.error_words("anisongdb", e.value) == net.SONG_SEARCH_OFF
    net.lift_pauses()  # (Search DB of one song: when it is back is known)
    with pytest.raises(net.SongSearchOff) as e:
        anime._anisong_request({"artist_search_filter": {"search": "y"}})
    assert len(asked) == 1 and net.is_outage(e.value)  # not even asked
    anime._anisong_request(by_anime)
    assert len(asked) == 2 and not net.is_down("anisongdb") and net.last_error("anisongdb") == ""
    state = next(s for s in net.status_report() if s["provider"] == "anisongdb")
    assert state["state"] == "up" and state["note"] == f"song search is off until {net._clock(net.song_search_until())}"
    monkeypatch.setattr(net, "_song_search_off_until", time.time() - 1)  # over
    anime._anisong_request(by_song)
    assert len(asked) == 3


@pytest.mark.parametrize("status, left", [
    ({"active": True, "remaining_minutes": 23, "remaining_seconds": 1385}, 1385),  # all that is left, in seconds
    ({"active": True, "remaining_minutes": 23, "remaining_seconds": 5}, 1385),     # minutes and seconds
    ({"active": True, "remaining_minutes": 0, "remaining_seconds": 40}, 40),
    ({"active": False, "remaining_minutes": None, "remaining_seconds": None}, None),
    ({"active": True, "remaining_minutes": 9000, "remaining_seconds": 0}, None), ([], None), (TimeoutError("timed out"), None)])
def test_when_ranked_ends(wire, monkeypatch, status, left):
    def opened(request, timeout, provider=""):
        assert request.full_url == net.RANKED_STATUS
        if isinstance(status, Exception):
            raise status
        return json.dumps(status).encode()
    monkeypatch.setattr(net, "_open", opened)
    monkeypatch.setattr(net, "ranked_schedule", lambda now: None)
    assert abs(net._ranked_end() - time.time() - (net.DOWN_PAUSE if left is None else left + net.RANKED_MARGIN)) < 5
    if left is None:
        end = datetime(2027, 1, 1, 3, 23, tzinfo=UTC)
        monkeypatch.setattr(net, "ranked_schedule", lambda now: end)
        assert net._ranked_end() == end.timestamp() + net.RANKED_MARGIN


@pytest.mark.parametrize("now, end", [
    ("2027-01-01T02:42", "2027-01-01T03:23"),  # America: seen that night; there it is still 2026
    ("2027-01-01T02:29", None), ("2027-01-01T03:23", None),
    ("2027-01-01T19:30", "2027-01-01T20:23"), ("2027-07-01T18:30", "2027-07-01T19:23"),  # Europe, winter and summer
    ("2027-07-01T01:30", "2027-07-01T02:23"),  # America, summer
    ("2027-01-01T11:30", "2027-01-01T12:23"), ("2027-07-01T11:30", "2027-07-01T12:23")])  # Japan: no summer time
def test_the_schedule_of_ranked(now, end):
    found = net.ranked_schedule(datetime.fromisoformat(now).replace(tzinfo=UTC))
    assert found == (datetime.fromisoformat(end).replace(tzinfo=UTC) if end else None)


def test_what_an_incomplete_search_says_about_ranked_time():
    def row(service, error):
        return {"step": "anime", "service": service, "ok": False, "error": error, "at": "2027-01-01T00:00:00+00:00"}
    off = {"open": ["anime"], "log": [row("anisongdb", net.SONG_SEARCH_OFF)]}
    both = {"open": ["anime"], "log": [*off["log"], row("anilist", "no answer (timeout)")]}
    assert search_log.message(off) == "Incomplete search: AnisongDB's song search was off"
    assert search_log.lacks_song_search(off) and search_log.lacks_song_search(both) and not search_log.lacks_song_search({})
    assert search_log.message(both) == "Incomplete search: 2 services did not respond"
