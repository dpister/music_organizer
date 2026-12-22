"""API usage (docs/plans/performance.md, part 3): the calls counted per song, acquire() waiting without the lock,
the kept answers (metadata/answers.py)."""
import json
import threading
import time
import urllib.error

import pytest

from music_organizer.metadata import answers, http


@pytest.fixture
def fetched(env, monkeypatch):
    """http._fetch replaced, no limits: the URLs asked, in order. An URL with "fail" answers 500."""
    http.reset()
    asked = []

    monkeypatch.setattr(http, "_limit", lambda provider: http.Limit(0, None, None, "test"))

    def fetch(url, provider, *a, **k):
        http.acquire(provider)  # (counts the call, as the real one)
        asked.append(url)
        if "fail" in url:
            raise urllib.error.HTTPError(url, 500, "server error", None, None)
        return json.dumps({"url": url, "n": len(asked)}).encode()
    monkeypatch.setattr(http, "_fetch", fetch)
    yield asked
    http.reset()


def test_a_search_asked_again_is_answered_from_the_kept_answers(fetched):
    url = "https://api.deezer.com/search/track?q=lemon"
    first = http.get_json(url, "deezer")
    with http.counting() as calls:
        assert http.get_json(url, "deezer") == first
    assert fetched == [url] and calls == {"deezer kept": 1}
    assert http.calls_text(calls) == "no calls (answered from the cache: 1)"


def test_fresh_asks_again_and_keeps_the_new_answer(fetched):
    url = "https://itunes.apple.com/search?term=lemon"
    http.get_json(url, "itunes")
    with answers.fresh():
        second = http.get_json(url, "itunes")
    assert len(fetched) == 2 and http.get_json(url, "itunes") == second and len(fetched) == 2


def test_an_old_answer_is_asked_again(fetched, monkeypatch):
    search, entry = "https://musicbrainz.org/ws/2/recording?query=lemon", "https://musicbrainz.org/ws/2/recording/x"
    http.get_json(search, "musicbrainz")
    http.get_json(entry, "musicbrainz")
    later = time.time() + 31 * answers.DAY  # a search is kept 30 days, an entry 90
    monkeypatch.setattr(answers.time, "time", lambda: later)
    http.get_json(search, "musicbrainz")
    http.get_json(entry, "musicbrainz")
    assert fetched == [search, entry, search]


def test_errors_and_other_services_are_never_kept(fetched):
    for _ in range(2):
        with pytest.raises(urllib.error.HTTPError):
            http.get_bytes("https://api.deezer.com/fail", "deezer", breaker=False)
        http.get_bytes("https://www.googleapis.com/youtube/v3/playlists?mine=true", "youtube_api")
        http.get_bytes("https://i.ytimg.com/vi/x/hq.jpg", "images")
    assert len(fetched) == 6


def test_kept_answers_can_be_emptied(fetched):
    http.get_json("https://api.deezer.com/track/1", "deezer")
    assert answers.size()[0] == 1
    answers.clear()
    assert answers.size()[0] == 0
    http.get_json("https://api.deezer.com/track/1", "deezer")
    assert len(fetched) == 2


def test_calls_are_counted_per_thread_and_provider(fetched):
    with http.counting() as outer:
        http.get_json("https://api.deezer.com/search?q=a", "deezer")
        with http.counting() as inner:
            http.get_json("https://itunes.apple.com/search?term=a", "itunes")
            http.get_json("https://itunes.apple.com/search?term=b", "itunes")
        threading.Thread(target=lambda: http.get_json("https://api.deezer.com/search?q=b", "deezer")).start()
    assert inner == {"itunes": 2} and outer == {"deezer": 1, "itunes": 2}  # (not the other thread's)


def test_a_wait_for_one_provider_doesnt_hold_up_another(env, monkeypatch):
    http.reset()
    monkeypatch.setitem(http.LIMITS, "itunes", http.Limit(1.0, None, None, "test"))
    http.acquire("itunes")
    waiting = threading.Thread(target=http.acquire, args=("itunes",))  # waits 1 s for its slot
    waiting.start()
    time.sleep(0.1)
    start = time.perf_counter()
    http.acquire("deezer")
    assert time.perf_counter() - start < 0.3
    waiting.join()
    http.reset()


def test_slots_of_one_provider_keep_their_gap_and_minute_limit(env, monkeypatch):
    http.reset()
    monkeypatch.setitem(http.LIMITS, "itunes", http.Limit(3.0, 3, None, "test"))
    waits = []
    monkeypatch.setattr(http.jobs, "sleep", lambda s: waits.append(round(s)))
    for _ in range(4):
        http.acquire("itunes")
    assert waits == [0, 3, 6, 60]  # each 3 s after the one before; the 4th: 60 s after the 1st (3 a minute)
    http.reset()
