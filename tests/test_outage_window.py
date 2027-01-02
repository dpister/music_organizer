"""A service that doesn't respond during a job of several songs: what LibSync asks, and what it does without an answer
(services/outages.py, docs/outages.md). No service is asked: `responds` says what `down` holds."""
from __future__ import annotations

import threading
import time
from dataclasses import replace

import pytest
import yt_dlp
from fastapi.testclient import TestClient
from test_outages import DOWN, two  # noqa: F401 - two: a fixture
from test_replay import _found, _song, online  # noqa: F401 - online: a fixture

from music_organizer import app as app_module
from music_organizer.config import save_config
from music_organizer.db.models import Track
from music_organizer.metadata import http
from music_organizer.services import jobs, outages
from music_organizer.sources import ytdlp


class Ctx:
    status, note = "done", ""

    def __init__(self, job_id=7):
        self.job_id = job_id

    def progress(self, *a):
        pass


@pytest.fixture
def down(env, monkeypatch):
    """The services that don't respond (to the small question); the clocks run fast."""
    http.reset()
    silent: set[str] = set()

    def responds(service):
        if service in silent:
            return False
        http._down_until.pop(service, None)  # (an answer ends the pause, as in http.check)
        return True
    monkeypatch.setattr(outages, "responds", responds)
    for name, value in (("ASK_FOR", 0.2), ("ASK_AGAIN", 0.05), ("RETRY", 0.05), ("WAIT_AT_MOST", 0.4),
                        ("SECOND_LOOK", 0), ("TICK", 0.01)):
        monkeypatch.setattr(outages, name, value)
    outages._standing.clear()
    yield silent
    outages._standing.clear()
    outages._watches.clear()


@pytest.fixture
def asked(monkeypatch):
    """Every question asked (its services), with the answer to give: answers.append("stop")."""
    questions, answers = [], []
    ask = outages.Watch.ask

    def listed(self):
        questions.append((set(self.down), self.default()))
        if answers:
            return answers.pop(0)
        return ask(self)
    monkeypatch.setattr(outages.Watch, "ask", listed)
    return questions, answers


def _run(ctx, keys, work, needs=(), song=lambda key: None, again=lambda key: True):
    """The songs in the order they were done."""
    order = []
    for _done, key in outages.songs(ctx, keys, work, needs, again):
        order.append(key)
        song(key)
    return order


def _until(cond):
    end = time.monotonic() + 5
    while not cond():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.005)


# ---------------- when it asks ----------------

def test_one_song_never_asks(down, asked):
    down.update(outages.MUSIC)
    assert _run(Ctx(), [1], outages.SEARCH, outages.MUSIC) == [1]
    assert asked[0] == []


def test_every_service_responds(down, asked):
    assert _run(Ctx(), [1, 2], outages.SEARCH, outages.MUSIC) == [1, 2] and asked[0] == []


def test_a_failed_call_is_no_outage_while_the_service_responds(down, asked):
    order = _run(Ctx(), [1, 2, 3], outages.SEARCH, song=lambda k: k == 1 and http.note_result("vocadb", "no connection"))
    assert order == [1, 2, 3, 1] and asked[0] == []  # the song it cost something is done again


def test_three_songs_in_a_row_are_an_outage_whatever_the_small_question_says(down, asked):
    asked[1].append("continue")
    order = _run(Ctx(), [1, 2, 3, 4, 5], outages.DOWNLOAD, song=lambda k: http.note_result("youtube", "it takes LibSync for a bot"))
    assert asked[0] == [({"youtube"}, "wait")]
    assert order == [1, 2, 3, 4, 5]  # not once more: it still doesn't respond to songs


def test_one_window_names_every_silent_service(down, asked):
    def song(key):
        if key == 2:
            down.update({"deezer", "itunes"})
            http.note_result("deezer", "no connection")
    asked[1].append("continue")
    _run(Ctx(), [1, 2, 3], outages.SEARCH, sorted(outages.MUSIC), song)
    assert asked[0] == [({"deezer", "itunes"}, "continue")]


# ---------------- without an answer ----------------

@pytest.mark.parametrize("work, silent, default", [
    (outages.SEARCH, {"deezer"}, "continue"), (outages.SEARCH, {"anisongdb"}, "continue"),
    (outages.SEARCH, {"images"}, "continue"), (outages.SEARCH, set(outages.MUSIC), "wait"),
    (outages.DOWNLOAD, {"youtube"}, "wait"), (outages.COVERS, {"images"}, "wait"),
])
def test_the_default_depends_on_what_the_job_can_still_do(down, asked, work, silent, default):
    down.update(silent)
    ctx = Ctx()
    order = _run(ctx, [1, 2], work, silent)
    assert asked[0] == [(silent, default)]
    if default == "continue":
        assert order == [1, 2] and ctx.status == "done"
    else:  # it waited as long as it may, then stopped
        assert order == [] and ctx.status == "cancelled" and "2 songs not done." in ctx.note


def test_waiting_ends_when_the_service_responds(down, asked, monkeypatch):
    monkeypatch.setattr(outages, "WAIT_AT_MOST", 30)
    down.add("youtube")
    threading.Timer(0.5, down.clear).start()
    ctx = Ctx()
    assert _run(ctx, [1, 2], outages.DOWNLOAD, ["youtube"]) == [1, 2] and ctx.status == "done"
    assert len(asked[0]) == 1


def test_the_window_closes_when_the_service_responds(down, asked, monkeypatch):
    monkeypatch.setattr(outages, "ASK_FOR", 30)
    down.add("youtube")
    threading.Timer(0.1, down.clear).start()
    assert _run(Ctx(), [1, 2], outages.DOWNLOAD, ["youtube"]) == [1, 2]


def test_after_waiting_one_song_is_tried_and_the_waiting_goes_on(down, asked):
    """YouTube answers the small question, but no song: every few minutes the same song is tried, no new window."""
    tried = []

    def song(key):
        tried.append(key)
        http.note_result("youtube", "it takes LibSync for a bot")
    ctx = Ctx()
    _run(ctx, range(20), outages.DOWNLOAD, ["youtube"], song)
    assert len(asked[0]) == 1 and tried[:5] == [0, 1, 2, 0, 0] and set(tried) == {0, 1, 2}
    assert ctx.status == "cancelled" and "20 songs not done." in ctx.note


def test_waiting_after_the_timer_ends_when_going_on_makes_sense_again(down, asked, monkeypatch):
    monkeypatch.setattr(outages, "WAIT_AT_MOST", 30)
    down.update(outages.MUSIC)
    threading.Timer(0.4, lambda: down.discard("deezer")).start()
    assert _run(Ctx(), [1, 2], outages.SEARCH, outages.MUSIC) == [1, 2]


def test_the_time_the_computer_slept_does_not_count(down, asked, monkeypatch):
    down.add("youtube")
    clock = {"ahead": 0.0}
    real, sleep = time.monotonic, jobs.sleep
    monkeypatch.setattr(outages.time, "monotonic", lambda: real() + clock["ahead"])

    def asleep(seconds):
        sleep(seconds)
        if (outages._watches[7]).mode == "waiting" and not clock["ahead"]:
            clock["ahead"] = 5000.0  # the lid was closed; YouTube responds again when it is opened
            threading.Timer(0.1, down.clear).start()
    monkeypatch.setattr(outages.jobs, "sleep", asleep)
    ctx = Ctx()
    assert _run(ctx, [1, 2], outages.DOWNLOAD, ["youtube"]) == [1, 2] and ctx.status == "done"


def test_a_used_up_budget_is_waited_for_until_midnight(down, asked, monkeypatch):
    monkeypatch.setattr(http, "budget_used", lambda s: "youtube" in down)
    monkeypatch.setattr(outages, "_to_midnight", lambda: 0.8)  # longer than WAIT_AT_MOST
    down.add("youtube")
    threading.Timer(0.8, down.clear).start()
    assert _run(Ctx(), [1, 2], outages.DOWNLOAD, ["youtube"]) == [1, 2]


# ---------------- your answers ----------------

def test_stop(down, asked):
    asked[1].append("stop")
    down.add("deezer")
    ctx = Ctx()

    def song(key):
        http.note_result("deezer", "no connection")
    assert _run(ctx, [1, 2, 3], outages.SEARCH, song=song, again=lambda key: False) == [1]
    assert ctx.status == "cancelled" and ctx.note == "Stopped: Deezer did not respond. 2 songs not done."


def test_continue_asks_once_and_does_the_songs_again_when_it_is_back(down, asked):
    asked[1].append("continue")
    down.add("deezer")

    def song(key):
        if "deezer" in down:
            http.note_result("deezer", "no connection")
        if key == 3:
            down.clear()
    assert _run(Ctx(), [1, 2, 3, 4], outages.SEARCH, ["deezer"], song, again=lambda key: key != 2) == [1, 2, 3, 4, 1, 3]
    assert len(asked[0]) == 1


def test_the_log_says_why_a_service_did_not_respond(down, asked, caplog):
    caplog.set_level("INFO", logger="libsync")
    down.add("vocadb")
    asked[1].append("continue")
    _run(Ctx(), [1, 2], outages.SEARCH, song=lambda k: k == 1 and http.note_result("vocadb", "no answer (timeout)"))
    assert "VocaDB did not respond: no answer (timeout)" in caplog.messages  # also when no window opens
    assert "VocaDB not responding (VocaDB: no answer (timeout)): continue" in caplog.messages


@pytest.mark.parametrize("back", [True, False])
def test_ranked_time_opens_no_window_and_the_songs_come_again_at_the_end(down, asked, monkeypatch, back):
    """AnisongDB's song search is off: done again at the end if ranked is over by then."""
    monkeypatch.setattr(http, "song_search_off", lambda: not back)
    off = http.SongSearchOff("anisongdb")
    order = _run(Ctx(), [1, 2, 3, 4, 5], outages.SEARCH, song=lambda k: k < 5 and http.note_outage("anisongdb", off))
    assert asked[0] == []
    assert order == [1, 2, 3, 4, 5] + ([1, 2, 3, 4] if back else [])


def test_waiting_for_another_service_does_not_repeat_the_songs_of_ranked_time(down, asked, monkeypatch):
    asked[1].append("wait")
    seen = []

    def song(key):
        seen.append(key)
        if key == 1 and seen.count(1) == 1:
            http.note_outage("anisongdb", http.SongSearchOff("anisongdb"))
        if key == 2 and seen.count(2) == 1:
            down.add("deezer")
            http.note_result("deezer", "no connection")
            threading.Timer(0.1, down.clear).start()
    assert _run(Ctx(), [1, 2, 3], outages.SEARCH, song=song) == [1, 2, 2, 3, 1]


def test_an_answer_can_be_changed_later(down, asked):
    asked[1].append("continue")
    down.add("deezer")
    ctx, order = Ctx(), []
    for _done, key in outages.songs(ctx, [1, 2, 3], outages.SEARCH, ["deezer"]):
        order.append(key)
        if key == 2:
            assert outages.state(7)["mode"] == "skipping"
            assert outages.answer(7, "stop")
    assert order == [1, 2] and ctx.status == "cancelled"
    assert not outages.answer(7, "wait")  # the job is over


def test_an_answer_holds_for_the_jobs_already_waiting(down, asked):
    asked[1].append("continue")
    down.add("deezer")
    _run(Ctx(1), [1, 2], outages.SEARCH, ["deezer"])
    outages._job_ended(1, idle=False)
    _run(Ctx(2), [1, 2], outages.SEARCH, ["deezer"])
    assert len(asked[0]) == 1
    outages._job_ended(2, idle=True)
    _run(Ctx(3), [1, 2], outages.SEARCH, ["deezer"])
    assert len(asked[0]) == 2


def test_waited_for_nothing_the_next_job_does_not_wait_again(down, asked):
    down.add("youtube")
    _run(Ctx(1), [1, 2], outages.DOWNLOAD, ["youtube"])
    start = time.monotonic()
    ctx = Ctx(2)
    assert _run(ctx, [1, 2], outages.DOWNLOAD, ["youtube"]) == [] and ctx.status == "cancelled"
    assert len(asked[0]) == 1 and time.monotonic() - start < 0.2


def test_stop_in_the_jobs_panel_ends_the_waiting(down):
    down.add("youtube")
    outages.ASK_FOR, before = 30, outages.ASK_FOR
    try:
        job = jobs.submit_tracks("download", "Download 2 songs", app_module.job_download, [901, 902])
        _until(lambda: (outages.state(job) or {}).get("mode") == "asking")
        assert jobs.cancel(job)
        jobs.wait_idle(5)
        assert outages.state(job) is None
    finally:
        outages.ASK_FOR = before


# ---------------- two jobs ask at once ----------------

def _two_jobs(monkeypatch, down, first, second):
    """Two jobs in threads; their services are silent. Returns (their contexts, the songs they did, the threads)."""
    monkeypatch.setattr(outages, "ASK_FOR", 30)
    monkeypatch.setattr(outages, "WAIT_AT_MOST", 30)
    ctxs, done, threads = [Ctx(1), Ctx(2)], {1: [], 2: []}, []
    for ctx, (work, services) in zip(ctxs, (first, second)):
        down.update(services)
        threads.append(threading.Thread(target=lambda c=ctx, w=work, s=services: done[c.job_id].extend(_run(c, [1, 2], w, s)), daemon=True))
        threads[-1].start()
        _until(lambda c=ctx: (outages.state(c.job_id) or {}).get("mode") in ("asking", "next"))
    return ctxs, done, threads


def _joined(threads):
    for t in threads:
        t.join(5)
        assert not t.is_alive()


def test_one_window_after_the_other(down, monkeypatch):
    ctxs, done, threads = _two_jobs(monkeypatch, down, (outages.SEARCH, {"images"}), (outages.DOWNLOAD, {"youtube"}))
    assert outages.state(1)["mode"] == "asking" and outages.state(2)["mode"] == "next"
    assert "Cover images" in outages.question()["title"]
    assert not outages.answer(2, "stop")  # not asked yet
    outages.answer(1, "stop")
    _until(lambda: outages.state(2)["mode"] == "asking")
    assert outages.state(2)["seconds"] >= 29  # its timer starts now
    outages.answer(2, "continue")
    _joined(threads)
    assert done == {1: [], 2: [1, 2]} and ctxs[0].status == "cancelled"


@pytest.mark.parametrize("choice", ["continue", "wait"])
def test_an_answer_about_the_same_service_holds_for_both(down, monkeypatch, choice):
    _ctxs, done, threads = _two_jobs(monkeypatch, down, (outages.DOWNLOAD, {"youtube"}), (outages.VIDEOS, {"youtube"}))
    outages.answer(1, choice)
    if choice == "wait":
        _until(lambda: (outages.state(1) or {}).get("mode") == (outages.state(2) or {}).get("mode") == "waiting")
        down.clear()
    _joined(threads)
    assert done == {1: [1, 2], 2: [1, 2]}


def test_a_window_that_is_next_is_not_needed_when_the_service_is_back(down, monkeypatch):
    _ctxs, done, threads = _two_jobs(monkeypatch, down, (outages.SEARCH, {"images"}), (outages.DOWNLOAD, {"youtube"}))
    down.discard("youtube")
    threads[1].join(5)
    assert done[2] == [1, 2] or outages.state(2)["mode"] == "next"
    outages.answer(1, "continue")
    _joined(threads)
    assert done[2] == [1, 2]


# ---------------- the jobs ----------------

def test_downloads_stop_instead_of_failing_one_by_one(down, asked, session, monkeypatch):
    songs = [_song(session, f"Song {i}") for i in range(10)]
    tried = []

    def fetch_song(s, track, c, **k):
        tried.append(track.id)
        with ytdlp._asking_youtube():
            raise yt_dlp.utils.DownloadError("ERROR: [youtube] x: Sign in to confirm you're not a bot")
    monkeypatch.setattr(app_module, "fetch_song", fetch_song)
    asked[1].append("stop")
    ctx = Ctx()
    message = app_module.job_download(ctx, [t.id for t in songs])
    assert len(tried) == 3 and message.startswith("Downloaded 0/10") and ctx.status == "cancelled"
    assert ctx.note == "Stopped: YouTube did not respond. 10 songs not done."


def test_a_playlist_is_not_read_when_you_stop(down, asked, monkeypatch):
    monkeypatch.setattr(app_module, "import_playlist", lambda *a, **k: pytest.fail("read"))
    down.add("youtube")
    asked[1].append("stop")
    ctx = Ctx()
    assert app_module.job_import(ctx, "https://youtube.com/playlist?list=x", "x") == "Nothing was imported."
    assert ctx.note == "Stopped: YouTube did not respond."


@pytest.mark.parametrize("message, why", [
    ("ERROR: [youtube] x: Sign in to confirm you're not a bot", "it takes LibSync for a bot"),
    ("HTTP Error 429: Too Many Requests", "too many requests"),
    ("Unable to download API page: getaddrinfo failed (connection)", "no connection"),
    ("ERROR: [youtube] x: Video unavailable. This video is private", ""),
    ("Requested format is not available", ""),
])
def test_what_counts_as_no_answer_from_youtube(message, why):
    assert ytdlp.no_answer(message) == why


# ---------------- the pages ----------------

def test_the_window_and_the_panel(down, session, monkeypatch):
    monkeypatch.setattr(outages, "ASK_FOR", 30)
    ids = [_song(session, f"Song {i}").id for i in range(3)]
    monkeypatch.setattr(app_module, "fetch_song", lambda *a, **k: None)
    down.add("youtube")
    with TestClient(app_module.app) as client:
        job = jobs.submit_tracks("download", "Download 3 songs", app_module.job_download, ids)
        _until(lambda: (outages.state(job) or {}).get("mode") == "asking")
        asks = client.get("/app/health").json()["question"]
        assert asks["title"] == "YouTube does not respond" and "Download 3 songs" in asks["text"]
        assert f'data-question="{asks["id"]}"' in client.get("/jobs").text
        window = client.get(f"/outage/{job}").text
        assert "3 songs left" in window and all(f'data-answer="{c}"' in window for c in ("wait", "continue", "stop"))
        assert client.post(f"/outage/{job}", data={"choice": "continue"}).status_code == 204
        jobs.wait_idle(5)
        assert client.get(f"/outage/{job}").text == "" and client.get("/app/health").json()["question"] is None


def test_a_search_of_one_song_knows_what_was_silent_a_moment_ago(env, session, monkeypatch):
    save_config(replace(env, music_db_lookup=True))
    http.reset()
    t = _song(session)
    http.note_status("deezer", False, "no connection")
    http._usage["status"]["deezer"]["at"] -= 185
    http.note_status("itunes", False, "no connection")
    http._usage["status"]["itunes"]["at"] -= http.SILENT_FOR + 1  # too long ago to say
    try:
        assert app_module.silent_services() == {"deezer": "Deezer did not respond 3 minutes ago"}
        with TestClient(app_module.app) as client:
            assert "Deezer did not respond 3 minutes ago" in client.get("/jobs").text
            assert 'data-asks="deezer itunes musicbrainz images"' in client.get(f"/tracks/{t.id}").text
            assert 'data-asks="deezer itunes musicbrainz images"' in client.get("/").text
    finally:
        http._usage.pop("status", None)


def test_search_db_of_one_song_asks_a_paused_service(two, session):  # noqa: F811
    t = _song(session)
    http._down_until["deezer"] = time.monotonic() + 300
    two["deezer"] = _found()
    app_module.job_check_db(Ctx(), [t.id], False, "", "you", True)
    session.expire_all()
    assert session.get(Track, t.id).db_status == "matched"


@pytest.mark.parametrize("how", ["stop", "answer"])
def test_a_silent_question_holds_up_neither_stop_nor_your_answer(env, monkeypatch, how):
    """While the job waits, a service is asked and takes until its timeout."""
    asked, release, left = threading.Event(), threading.Event(), []

    def responds(_service):
        if left and not asked.is_set():  # the job already waits (once: then its pause, http.DOWN_PAUSE)
            asked.set()
            release.wait(20)
        return False
    monkeypatch.setattr(outages, "responds", responds)
    for name, value in (("RETRY", 0.02), ("SECOND_LOOK", 0), ("TICK", 0.01)):
        monkeypatch.setattr(outages, name, value)
    monkeypatch.setattr(outages.Watch, "ask", lambda self: left.append(1) or "wait")
    outages._standing.clear()

    def job(ctx, ids):
        return f"{len(list(outages.songs(ctx, ids, outages.DOWNLOAD, ['youtube'])))} tried"
    try:
        job_id = jobs.submit("check", "x", job, [1, 2])
        assert asked.wait(5)
        began = time.monotonic()
        assert jobs.cancel(job_id) if how == "stop" else outages.answer(job_id, "continue")
        jobs.wait_idle(5)
        assert time.monotonic() - began < 3
    finally:
        release.set()
        outages._standing.clear()
