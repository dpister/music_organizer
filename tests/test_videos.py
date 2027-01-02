"""Dead videos: what YouTube's answers mean, what a gone video was (Wayback Machine), and replacing it by another
source of the same recording (docs/sources.md)."""
import os
import random
from pathlib import Path

import pytest
import yt_dlp
from fastapi.testclient import TestClient
from sqlmodel import select

from music_organizer import config
from music_organizer.app import app
from music_organizer.db.models import AudioFile, ChangeLog, Source, Track
from music_organizer.services import history
from music_organizer.importers.youtube_playlist import import_entries
from music_organizer.metadata import archive
from music_organizer.metadata.fingerprint import similarity
from music_organizer.services import file_types, jobs, matching, videos
from music_organizer.services.library import create_playlist, names_source, preferred_source
from music_organizer.services.naming import video_detection
from music_organizer.sources import ytdlp
from music_organizer.sources.ytdlp import classify_error
from tests.conftest import has_action, make_mp3

# ---------- what YouTube says ----------

# Real yt-dlp errors (2026-12)
TERMINATED = ("ERROR: [youtube] EuJ6UR_pD5s: Video unavailable. This video is no longer available because the YouTube "
              "account associated with this video has been terminated.")
AGE = ("ERROR: [youtube] lQzu4721Cvw: Sign in to confirm your age. This video may be inappropriate for some users. "
       "Use --cookies-from-browser or --cookies for the authentication. See  https://github.com/yt-dlp/yt-dlp/wiki")


@pytest.mark.parametrize("message, state", [
    (TERMINATED, "gone"),
    (AGE, "age"),
    ("ERROR: [youtube] x: Private video. Sign in if you've been granted access to this video", "gone"),
    ("ERROR: [youtube] x: Video unavailable. This video has been removed by the uploader", "gone"),
    ("ERROR: [youtube] x: Video unavailable. This video is no longer available due to a copyright claim by X", "gone"),
    ("ERROR: [youtube] x: The uploader has not made this video available in your country", "blocked"),
    ("ERROR: [youtube] x: Video unavailable. This video contains content from X, who has blocked it in your country "
     "on copyright grounds", "blocked"),
    ("ERROR: [youtube] x: Join this channel to get access to members-only content like this video", "members"),
    # not an answer about the video: nothing changes
    ("ERROR: [youtube] x: Video unavailable. This content isn't available, try again later.", ""),
    ("ERROR: [youtube] x: Sign in to confirm you're not a bot.", ""),
    ("ERROR: [youtube] x: Requested format is not available. Use --list-formats for a list of available formats", ""),
    ("ERROR: unable to download video data: HTTP Error 403: Forbidden", ""),
])
def test_classify_error(message, state):
    assert classify_error(message)[0] == state


def test_classify_error_reason_is_youtubes_words():
    assert classify_error(AGE)[1] == "Sign in to confirm your age. This video may be inappropriate for some users."
    assert classify_error("[youtube] Video unavailable. This video is private")[1] == \
        "Video unavailable. This video is private"
    assert classify_error(TERMINATED)[1].startswith("Video unavailable. This video is no longer available")


def _fake_youtube(monkeypatch, answer, warning=""):
    """yt-dlp's YoutubeDL that answers every video with `answer` (an info dict, or an error message), after logging
    `warning` (with ignore_no_formats_error, why a video can't be played is only a warning)."""
    class FakeYDL:
        def __init__(self, opts): self.opts = opts
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def extract_info(self, url, download=False):
            if warning:
                self.opts["logger"].warning(warning)
            if isinstance(answer, str):
                raise yt_dlp.utils.DownloadError(answer)
            return answer
    monkeypatch.setattr(videos.yt_dlp, "YoutubeDL", FakeYDL)


def _song(session, title="World is Mine", artist="supercell", vid="aaa", **src):
    t = Track(title=title, artist=artist)
    session.add(t)
    session.flush()
    s = Source(track_id=t.id, external_id=vid, url=f"https://www.youtube.com/watch?v={vid}", **src)
    session.add(s)
    session.flush()
    t.preferred_source_id = s.id
    session.commit()
    return t, s


def test_check_video_states(env, session, monkeypatch):
    t, s = _song(session, title="NANI", vid="lQzu4721Cvw")
    _fake_youtube(monkeypatch, AGE)
    assert videos.check_video(session, s, env) == "age"
    assert s.alive and s.video_state == "age"  # 18+ is not dead: it needs cookies
    _fake_youtube(monkeypatch, "ERROR: [youtube] x: Video unavailable. This content isn't available, try again later.")
    assert videos.check_video(session, s, env) is None and s.video_state == "age"  # no answer: nothing changes
    _fake_youtube(monkeypatch, TERMINATED)
    assert videos.check_video(session, s, env) == "gone" and not s.alive
    _fake_youtube(monkeypatch, {"id": "lQzu4721Cvw", "title": "NANI THE FUCK!!", "channel": "Camellia", "duration": 262})
    assert videos.check_video(session, s, env) == "" and s.alive and s.unavailable_reason == ""
    # yt-dlp's stub for a video it can't play: the reason is only a warning, the title is no title
    _fake_youtube(monkeypatch, {"id": "lQzu4721Cvw", "title": "youtube video #lQzu4721Cvw", "formats": []},
                  warning=TERMINATED.replace("ERROR: ", ""))
    assert videos.check_video(session, s, env) == "gone" and s.title == "NANI THE FUCK!!"
    _fake_youtube(monkeypatch, {"id": "lQzu4721Cvw", "title": "youtube video #lQzu4721Cvw", "formats": []},
                  warning="n challenge solving failed: Some formats may be missing")
    assert videos.check_video(session, s, env) is None and s.video_state == "gone"  # no answer: nothing changes


def test_import_keeps_dead_video_with_state(env, session):
    pl = create_playlist(session, "P")
    session.commit()
    r = import_entries(session, env, [{"id": "EuJ6UR_pD5s", "title": None}], pl, fetch_covers=False)
    assert r.dead_track_ids == [r.new_track_ids[0]]
    src = session.exec(select(Source)).one()
    assert (src.alive, src.video_state) == (False, "gone")
    # listed with its details again: it is back
    import_entries(session, env, [{"id": "EuJ6UR_pD5s", "title": "World is Mine", "channel": "c"}], pl,
                   fetch_covers=False)
    session.refresh(src)
    assert (src.alive, src.video_state) == (True, "")


# ---------- the Wayback Machine ----------

PAGE_2011 = """<html><head><title>YouTube - 【手描き】ワールドイズマイン【PV】~ Hatsune Miku - World is Mine</title>
<meta name="title" content="【手描き】ワールドイズマイン【PV】~ Hatsune Miku - World is Mine">
<meta name="description" content="Hatsune Miku&#39;s World is Mine PV! From nico nico!">
</head><body><script>var swfConfig = {"url": "x&amp;length_seconds=254&amp;video_id=EuJ6UR_pD5s"}</script></body>"""
PAGE_2020 = r"""<meta property="og:title" content="【手描き】ワールドイズマイン【PV】~ Hatsune Miku - World is Mine">
<script>ytplayer.config = {"args":{"player_response":"{\"videoDetails\":{\"lengthSeconds\":\"253\",
\"author\":\"Deviant Otaku\"},\"microformat\":{\"publishDate\":\"2008-12-14\",\"ownerChannelName\":\"Deviant Otaku\"}}"}}
</script>"""
PAGE_DEAD = "<html><head><title>YouTube</title></head><body>This video isn't available any more</body></html>"


def test_parse_watch_page_old_and_new_layouts():
    old = archive.parse_watch_page(PAGE_2011)
    assert old["title"] == "【手描き】ワールドイズマイン【PV】~ Hatsune Miku - World is Mine"
    assert old["duration"] == 254 and old["description"] == "Hatsune Miku's World is Mine PV! From nico nico!"
    new = archive.parse_watch_page(PAGE_2020)
    assert (new["channel"], new["duration"], new["upload_date"]) == ("Deviant Otaku", 253, "20081214")
    assert archive.parse_watch_page(PAGE_DEAD) == {}


def test_lookup_finds_the_newest_copy_that_shows_the_video(monkeypatch):
    # 40 copies, newest first: the 25 newest were saved after the video died
    stamps = [f"2026{i:04d}000000" for i in range(40, 0, -1)]
    read = []

    def fake_bytes(url, provider, **kw):
        stamp = url.split("/web/")[1].split("id_")[0]
        read.append(stamp)
        return (PAGE_DEAD if stamps.index(stamp) < 25 else PAGE_2020.replace("253", stamp[4:8])).encode()
    monkeypatch.setattr(archive, "saved_copies", lambda vid: stamps)
    monkeypatch.setattr(archive.http, "get_bytes", fake_bytes)
    found = archive.lookup("EuJ6UR_pD5s")
    assert found["duration"] == float(stamps[25][4:8])  # the newest copy that still shows it
    assert len(read) <= archive.PAGES_TRIED


def test_gone_video_gets_its_names_from_the_archive(env, monkeypatch):
    from music_organizer.db.session import get_engine
    from sqlmodel import Session
    with Session(get_engine()) as session:
        pl = create_playlist(session, "P")
        session.commit()
        import_entries(session, env, [{"id": "EuJ6UR_pD5s", "title": None}], pl, fetch_covers=False)
        t = session.exec(select(Track)).one()
        assert videos.is_placeholder(t)
        tid = t.id
    _fake_youtube(monkeypatch, TERMINATED)
    monkeypatch.setattr(videos.archive, "lookup", lambda vid: {
        "title": "【手描き】ワールドイズマイン【PV】~ Hatsune Miku - World is Mine", "channel": "Deviant Otaku",
        "duration": 253.0, "description": "", "archived": "2020-01-15"})
    with TestClient(app) as client:
        row = client.post(f"/tracks/{tid}/act/video_check").text
        assert "Checking…" in row
        jobs.wait_idle()
        row = client.get(f"/tracks/{tid}/row").text
        assert "Video gone" in row and "Find another source" in row and "Add source link" in row
        assert "Search on YouTube" in row and "youtube.com/results?search_query=" in row
        assert "Wayback Machine (2020-01-15)" in row
        assert 'data-tab="gone">1<' in client.get("/").text
    with Session(get_engine()) as session:
        t = session.get(Track, tid)
        assert t.title == "World is Mine" and "Hatsune Miku" in t.artist  # (+ the channel: a vocal synth rule)
        assert preferred_source(session, t).duration == 253


# ---------- the same sound ----------

def test_similarity():
    rng = random.Random(1)
    a = [rng.getrandbits(32) for _ in range(900)]
    b = [rng.getrandbits(32) for _ in range(900)]
    assert similarity(a, a) == 1.0
    assert similarity(a, [0, 0, 0, 0, 0] + a) == 1.0  # a longer intro
    assert similarity(a, b) < 0.6


# ---------- another source ----------

def _setup_find(monkeypatch, results, sounds):
    """YouTube search answers `results`; the audio of video id X sounds `sounds[X]` alike to the song's file."""
    mine = [i * 7919 for i in range(400)]
    monkeypatch.setattr(videos, "search", lambda q, cfg, n=15: results)
    monkeypatch.setattr(videos, "fpcalc_path", lambda configured="": "fpcalc")

    def fake_fetch(url, cfg, folder):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (url.rsplit("=", 1)[1] + ".m4a")
        path.write_bytes(b"audio of " + path.stem.encode())
        return path
    monkeypatch.setattr(videos, "fetch_audio", fake_fetch)
    flip = {vid: int(32 * (1 - s)) for vid, s in sounds.items()}

    def fake_raw(path, fpcalc, seconds=120):
        vid = Path(path).stem
        if vid in flip:  # flip that many bits of each number
            return 300.0, [x ^ ((1 << flip[vid]) - 1) for x in mine]
        return 300.0, mine
    monkeypatch.setattr(videos, "raw_fingerprint", fake_raw)


def _with_file(session, env, t):
    rel = f"x/{t.id}.mp3"
    make_mp3(env.library_path / rel)
    session.add(AudioFile(track_id=t.id, path=rel, format="mp3", fingerprint="310:AQAA"))
    session.commit()


RESULTS = [
    {"id": "cover1", "title": "Magia - Kalafina (piano cover)", "channel": "Someone", "duration": 310},
    {"id": "tv1", "title": "Kalafina - Magia (TV size)", "channel": "Aniplex", "duration": 90},
    {"id": "nc1", "title": "Nightcore - Magia", "channel": "NC", "duration": 310},
    {"id": "off1", "title": "Kalafina - Magia", "channel": "Kalafina Official YouTube Channel", "duration": 310},
    {"id": "fan1", "title": "Madoka Magica ED Magia full", "channel": "fan", "duration": 311},
]


def test_find_sources_for_selected_songs_only_prepares(env, session, monkeypatch):
    """Actions box: like the button of one song. The sources are found, fetched and compared, nothing is chosen, not
    even the same sound. A song that already has other sources is left alone."""
    t, dead = _song(session, title="Magia", artist="Kalafina", vid="dead1", alive=False, video_state="gone")
    dead.title, dead.uploader, dead.duration = "[FULL] Mahou Shoujo Madoka★Magica ED 『Magia』", "AnimeSongs", 310
    t2, _ = _song(session, title="Other", artist="Someone", vid="dead2", alive=False, video_state="gone")
    session.add(Source(track_id=t2.id, external_id="had", url="https://www.youtube.com/watch?v=had", title="Other", origin="search"))
    session.commit()
    _with_file(session, env, t)
    _setup_find(monkeypatch, RESULTS, {"off1": 0.97, "fan1": 0.95, "cover1": 0.6})
    with TestClient(app) as client:
        client.post("/tracks/bulk", data={"ids": [t.id, t2.id], "action": "video_find"})
        jobs.wait_idle()
        assert "Show alternative sources (" in client.get(f"/tracks/{t.id}/row").text
        assert "Show alternative sources (1)" in client.get(f"/tracks/{t2.id}/row").text
    session.expire_all()
    assert preferred_source(session, t).external_id == "dead1" and preferred_source(session, t2).external_id == "dead2"
    found = videos.alternatives(session, t)
    assert {"off1", "fan1"} <= {s.external_id for s in found} and all(s.sound_match for s in found)
    assert videos.preview_file("off1")  # the first is ready to play
    # TV size (length), nightcore (variant) were never considered
    assert not {"tv1", "nc1"} & {s.external_id for s in found}
    # chosen: the names still come from the song's own video
    videos.use_source(session, t, next(s for s in found if s.external_id == "off1"))
    session.commit()
    new = preferred_source(session, t)
    assert (new.external_id, new.replacement, new.suggested) == ("off1", True, False)
    assert names_source(session, t).external_id == "dead1"
    assert video_detection(session, t, env).values["title"] != "Kalafina - Magia"


def test_show_source_opens_the_window_with_it(env, session):
    """Song page: every source but the one in use can be shown, also one that is gone."""
    t, gone = _song(session, title="Magia", artist="Kalafina", vid="dead1", alive=False, video_state="gone")
    used, other = (Source(track_id=t.id, external_id=x, url=f"https://www.youtube.com/watch?v={x}", title=x) for x in ("used", "other"))
    session.add_all([used, other])
    session.commit()
    t.preferred_source_id = used.id
    session.commit()
    with TestClient(app) as client:
        page = client.get(f"/tracks/{t.id}").text
        assert page.count("Show source") == 2 and "Use this" not in page
        window = client.get(f"/tracks/{t.id}/picker/{other.id}").text
        assert f"/picker/{other.id}/local" in window and f"/picker/{other.id}/audio" in window
        window = client.get(f"/tracks/{t.id}/picker/{gone.id}").text
        assert f"/picker/{gone.id}/local" in window and "This source is gone" in window and f"/picker/{gone.id}/audio" not in window
        assert client.post(f"/tracks/{t.id}/picker/{gone.id}/local").headers["HX-Refresh"] == "true"
        jobs.wait_idle()
    session.expire_all()
    assert t.preferred_source_id == gone.id


def test_find_more_sources_keeps_the_ones_there_are(env, session, monkeypatch):
    t, _dead = _song(session, title="Magia", artist="Kalafina", vid="dead1", alive=False, video_state="gone")
    _dead.title, _dead.uploader, _dead.duration = "[FULL] Mahou Shoujo Madoka★Magica ED 『Magia』", "AnimeSongs", 310
    session.add(Source(track_id=t.id, external_id="had", url="https://www.youtube.com/watch?v=had", title="Had", suggested=True,
                       origin="search"))
    session.commit()
    _setup_find(monkeypatch, RESULTS, {})
    with TestClient(app) as client:
        assert "Find more sources" in client.get(f"/tracks/{t.id}").text
        client.post(f"/tracks/{t.id}/find-more")
        jobs.wait_idle()
    session.expire_all()
    found = {s.external_id for s in videos.suggestions(session, t)}
    assert {"had", "off1"} <= found


def _find(session, env, t):
    """Search and compare, as the button does."""
    from music_organizer import app as app_module
    jobs.submit_tracks("videos", "find", app_module.job_find_sources, [t.id])
    jobs.wait_idle()
    session.expire_all()


def test_find_sources_only_suggests_when_the_sound_differs(env, session, monkeypatch):
    t, _dead = _song(session, title="Magia", artist="Kalafina", vid="dead1", alive=False, video_state="gone",
                     duration=310)
    _with_file(session, env, t)
    _setup_find(monkeypatch, RESULTS, {"off1": 0.78, "fan1": 0.8, "cover1": 0.6})
    _find(session, env, t)
    assert preferred_source(session, t).external_id == "dead1"
    found = videos.suggestions(session, t)
    assert [s.external_id for s in found][0] == "fan1" and all(s.suggested for s in found)
    from music_organizer import app as app_module
    covers, searched = [], []
    monkeypatch.setattr(matching, "apply_cover", lambda track, urls, source: covers.append(urls[0]) or True)
    with TestClient(app) as client:
        page = client.get(f"/tracks/{t.id}").text
        assert f"Show alternative sources ({len(found)})" in page and 'id="suggestions"' in page
        # the window shows one at a time with a preview, in a fixed order (not by sound: that comes in while you look)
        found = videos.alternatives(session, t)
        window = client.post(f"/tracks/{t.id}/picker").text
        assert f"/picker/{found[0].id}/audio" in window and "Sounds different from your audio file (" in window
        assert "Show next" in window and "Find more sources" not in window
        # Show next and Previous source only look: nothing is marked as wrong
        assert f'hx-get="/tracks/{t.id}/picker/{found[1].id}"' in window and "Previous source" not in window
        window = client.get(f"/tracks/{t.id}/picker/{found[1].id}").text
        assert f"/picker/{found[1].id}/audio" in window and "Previous source" in window
        assert f'hx-get="/tracks/{t.id}/picker/{found[0].id}"' in window
        window = client.get(f"/tracks/{t.id}/picker/{found[0].id}").text
        assert f"/picker/{found[0].id}/audio" in window and "Previous source" not in window
        session.expire_all()
        assert videos.wrong_sources(session, t) == []
        # Find more sources is only on the last one: YouTube is searched, the ones you saw stay
        window = client.get(f"/tracks/{t.id}/picker/{found[-1].id}").text
        assert has_action(window, "video_more") and "Show next" not in window
        monkeypatch.setattr(app_module, "_search_sources", lambda track, more=False: searched.append((track.id, more)))
        window = client.post(f"/tracks/{t.id}/picker/{found[-1].id}/more").text
        assert "Nothing (more)" in window and f'hx-get="/tracks/{t.id}/picker/{found[-1].id}"' in window  # Previous source
        session.expire_all()
        assert searched == [(t.id, True)] and len(videos.alternatives(session, t)) == len(found)
        # Mark wrong source: only the one shown, then the next one
        assert has_action(client.get(f"/tracks/{t.id}/picker/{found[0].id}").text, "source_wrong")
        window = client.post(f"/tracks/{t.id}/picker/{found[0].id}/wrong").text
        assert f"/picker/{found[1].id}/audio" in window and "Previous source" not in window
        session.expire_all()
        assert [s.id for s in videos.wrong_sources(session, t)] == [found[0].id] and len(searched) == 1
        # you choose it: it stands in for the dead one, the others are discarded, then as on import: the cover
        chosen = found[1]
        r = client.post(f"/tracks/{t.id}/picker/{chosen.id}/local")
        assert r.headers.get("HX-Refresh") == "true"
        jobs.wait_idle()
        session.expire_all()
        src = preferred_source(session, t)
        assert (src.external_id, src.replacement, src.suggested) == (chosen.external_id, True, False)
        assert videos.suggestions(session, t) == []
        assert covers and chosen.external_id in covers[0]  # the new video's thumbnail
        # the one you skipped is a wrong source (kept, never suggested again); Forget lets a search find it again
        wrong = videos.wrong_sources(session, t)
        assert [w.external_id for w in wrong] == [found[0].external_id]
        page = client.get(f"/tracks/{t.id}").text
        assert "Wrong sources" in page and page.index("Wrong sources") > page.index('id="sources"')
        # it is in the History, and Undo brings the old video back, and the sources it discarded
        change = session.exec(select(ChangeLog).where(ChangeLog.field == "video")).one()
        assert change.old_value.endswith("(youtube:dead1)") and chosen.external_id in change.new_value
        client.post(f"/tracks/{t.id}/history/{change.action_id}/undo")
        jobs.wait_idle()
        wrong_id = wrong[0].id
        client.post(f"/tracks/{t.id}/sources/{wrong_id}/forget")
    session.expire_all()
    assert preferred_source(session, t).external_id == "dead1" and not preferred_source(session, t).replacement
    # forgotten: back among the suggestions, as before
    assert videos.wrong_sources(session, t) == []
    assert sorted(s.id for s in videos.suggestions(session, t)) == sorted(s.id for s in found)


def test_source_window_searches_and_never_uses_on_its_own(env, session, monkeypatch):
    """No sources found yet: the window searches (one at a time is shown, nothing is used without you, even the
    same sound); Find more sources goes on with the new ones and keeps the old; nothing new: a link of your own."""
    t, _dead = _song(session, title="Magia", artist="Kalafina", vid="dead1", alive=False, video_state="gone",
                     duration=310)
    _with_file(session, env, t)
    _setup_find(monkeypatch, RESULTS[3:4], {"off1": 0.99})
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/picker")
        jobs.wait_idle()
        window = client.get(f"/tracks/{t.id}/picker").text
        assert "<audio" in window and "Sounds the same as your audio file (" in window
        assert preferred_source(session, t).external_id == "dead1"
        assert has_action(window, "video_more") and "Show next" not in window  # the last one
        off1 = videos.suggestions(session, t)[0]
        client.post(f"/tracks/{t.id}/picker/{off1.id}/more")  # the same results: nothing new
        jobs.wait_idle()
        window = client.get(f"/tracks/{t.id}/picker?after={off1.id}").text
        assert "Nothing (more) to show" in window and 'name="where"' in window
        assert f'hx-get="/tracks/{t.id}/picker/{off1.id}"' in window  # Previous source
        window = client.post(f"/tracks/{t.id}/picker-link", data={"url": " ", "after": off1.id}).text
        assert "Paste the link" in window and 'name="where"' in window  # still the field for the link
        # YouTube has another one now: the window goes on with it, the one you saw is still there
        monkeypatch.setattr(videos, "search", lambda q, cfg, n=15: RESULTS[3:])
        client.post(f"/tracks/{t.id}/picker/{off1.id}/more")
        jobs.wait_idle()
        session.expire_all()
        assert [s.external_id for s in videos.alternatives(session, t)] == ["off1", "fan1"]
        fan1 = videos.alternatives(session, t)[1]
        window = client.get(f"/tracks/{t.id}/picker?after={off1.id}").text
        assert f"/picker/{fan1.id}/audio" in window and "Previous source" in window
        # the last one is wrong: the one before; none left: YouTube is searched, never for the wrong ones
        window = client.post(f"/tracks/{t.id}/picker/{fan1.id}/wrong").text
        assert f"/picker/{off1.id}/audio" in window
        client.post(f"/tracks/{t.id}/picker/{off1.id}/wrong")
        jobs.wait_idle()
        session.expire_all()
        assert videos.alternatives(session, t) == [] and len(videos.wrong_sources(session, t)) == 2
        assert "Nothing (more) to show" in client.get(f"/tracks/{t.id}/picker").text


def test_channel_is_the_producer_only_when_the_video_says_so(monkeypatch):
    from music_organizer.services.matching import channel_as_producer, voice_producers
    # a fan re-upload (World is Mine by channel "Deviant Otaku", 2026-12-14)
    desc = "Hatsune Miku's World is Mine PV! From nico nico! http://www.nicovideo.jp/watch/sm5473120"
    assert channel_as_producer("Deviant Otaku", "【手描き】ワールドイズマイン【PV】~ Hatsune Miku - World is Mine", desc) == ""
    assert channel_as_producer("someone", "Hatsune Miku - World is Mine [English subs]") == ""
    # the video doesn't name the channel: not the producer
    assert channel_as_producer("混乱P", "【GUMI】 GAME OVER") == ""
    # it does (title or description): the producer
    assert channel_as_producer("DECO*27", "DECO*27 - ヴァンパイア feat. 初音ミク") == "DECO*27"
    assert channel_as_producer("Orangestar", "【IA】Alice in 冷凍庫", "Music: Orangestar") == "Orangestar"
    assert channel_as_producer("UNIVERSAL MUSIC JAPAN", "初音ミク - x", "UNIVERSAL MUSIC JAPAN") == ""
    # VocaDB knows the producer: it comes first
    from music_organizer.metadata import vocadb
    monkeypatch.setattr(vocadb, "producers", lambda title, sung_by, length=None:
                        ["KonranP"] if title == "GAME OVER" and sung_by == ["GUMI"] else [])
    src = Source(external_id="x", url="u", title="【GUMI】 GAME OVER", uploader="混乱P")
    assert voice_producers("GAME OVER", ["GUMI"], src) == ["KonranP"]
    assert voice_producers("Other", ["GUMI"], src) == []


def test_age_restricted_song_row(env, session):
    t, _s = _song(session, title="NANI", vid="lQzu4721Cvw", video_state="age")
    with TestClient(app) as client:
        row = client.get(f"/tracks/{t.id}/row").text
        assert ">18+" in row and "Set YouTube cookies and Deno" in row and "Find another source" in row
        page = client.get("/").text
        assert 'data-tab="gone">0<' in page and 'data-tab="age">1<' in page  # 18+ is not gone


# ---------- the jobs panel ----------

def test_finished_jobs_leave_the_panel(env, session):
    from datetime import timedelta

    from music_organizer.db.models import Job, utcnow
    now = utcnow()
    session.add_all([
        Job(kind="x", label="Old done", status="done", finished_at=now - timedelta(minutes=5)),
        Job(kind="x", label="Fresh done", status="done", finished_at=now - timedelta(seconds=30)),
        Job(kind="x", label="Failed a while ago", status="failed", finished_at=now - timedelta(minutes=5)),
        Job(kind="x", label="Failed long ago", status="failed", finished_at=now - timedelta(hours=1)),
    ])
    session.commit()
    with TestClient(app) as client:
        html = client.get("/jobs").text
        assert "Fresh done" in html and "Failed a while ago" in html
        assert "Old done" not in html and "Failed long ago" not in html
        fresh = session.exec(select(Job).where(Job.label == "Fresh done")).one()
        assert "Fresh done" not in client.post(f"/jobs/{fresh.id}/dismiss").text
        assert "Failed a while ago" not in client.post("/jobs/clear").text


# ---------- 18+: cookies only where needed ----------

def test_cookies_only_for_what_needs_them(env, session, monkeypatch, tmp_path):
    from music_organizer.sources import ytdlp
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    env.cookies_file = str(cookies)
    assert "cookiefile" not in ytdlp.base_opts(env)
    # yt-dlp gets a copy: what it writes back (YouTube expiring the sign-in) never touches your file
    used = ytdlp.base_opts(env, cookies=True)["cookiefile"]
    assert used != str(cookies) and open(used).read() == cookies.read_text()
    open(used, "w").write("emptied by yt-dlp")
    assert cookies.read_text() == "# Netscape HTTP Cookie File\n"
    seen = []

    class FakeYDL:  # 18+: YouTube asks for the age unless signed in
        def __init__(self, opts): self.opts = opts
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def extract_info(self, url, download=False):
            seen.append("cookiefile" in self.opts)
            if "cookiefile" not in self.opts:
                raise yt_dlp.utils.DownloadError(AGE)
            return {"id": "lQzu4721Cvw", "title": "NANI THE FUCK!!", "duration": 262, "age_limit": 18}
    monkeypatch.setattr(videos.yt_dlp, "YoutubeDL", FakeYDL)
    assert ytdlp.base_opts(env, cookies=True)["cookiefile"] != used  # one each: two jobs can ask at once
    copies = len(list(config.local_dir().glob("cookies-in-use*")))
    t, s = _song(session, title="NANI", vid="lQzu4721Cvw")
    assert videos.check_video(session, s, env) == "age" and s.alive  # asked again, signed in: still 18+
    assert seen == [False, True]
    assert len(list(config.local_dir().glob("cookies-in-use*"))) == copies  # its own copy is deleted
    os.utime(used, (1, 1))  # left behind by a crash
    ytdlp.base_opts(env, cookies=True)
    assert not os.path.exists(used)
    # a normal video never carries the account
    seen.clear()
    _fake_youtube(monkeypatch, {"id": "x", "title": "Song", "duration": 200})
    assert ytdlp.read_video("https://www.youtube.com/watch?v=x", env)[1] == ""


def test_source_window_plays_the_audio_kept_from_the_comparison(env, session, monkeypatch):
    """The preview is the source's own audio (YouTube refuses many embedded players): the file downloaded for the
    sound comparison is kept; one that wasn't compared is fetched when you press play."""
    t, _dead = _song(session, title="Magia", artist="Kalafina", vid="dead1", alive=False, video_state="gone",
                     duration=310)
    _with_file(session, env, t)
    _setup_find(monkeypatch, RESULTS[3:4], {"off1": 0.97})

    def fake_fetch(url, cfg, folder):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (url.rsplit("=", 1)[1] + ".m4a")
        path.write_bytes(b"audio of " + path.stem.encode())
        return path
    monkeypatch.setattr(videos, "fetch_audio", fake_fetch)
    monkeypatch.setattr(videos, "raw_fingerprint", lambda path, fpcalc, seconds=120: (300.0, [1, 2, 3] * 100))
    _find(session, env, t)
    off1 = videos.suggestions(session, t)[0]
    assert videos.preview_file("off1") is not None  # kept from the comparison
    with TestClient(app) as client:
        r = client.get(f"/tracks/{t.id}/picker/{off1.id}/audio")
        assert r.status_code == 200 and r.content == b"audio of off1" and r.headers["content-type"] == "audio/mp4"
    videos.preview_file("off1").unlink()
    assert videos.fetch_preview(off1, env).read_bytes() == b"audio of off1"  # fetched again


def test_download_asks_again_when_the_server_does_not_answer(env, monkeypatch):
    """Over IPv4 first; a connection that fails is asked for anew (another server), a video that is gone is not."""
    asked, answers = [], []

    class FakeYDL:
        def __init__(self, opts):
            asked.append(opts.get("source_address"))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def extract_info(self, url, download):
            answer = answers.pop(0)
            if isinstance(answer, str):
                raise yt_dlp.utils.DownloadError(answer)
            return answer

        def process_info(self, info):
            pass
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(videos.http, "acquire", lambda *a: None)
    answers[:] = ["[download] Got error: Connection to rr1 timed out. (connect timeout=10.0)", {"id": "x"}]
    assert ytdlp.download("u", env) == {"id": "x"} and asked == ["0.0.0.0", None]
    answers[:] = ["unable to download video data: HTTP Error 403: Forbidden", {"id": "x"}]
    assert ytdlp.download("u", env) == {"id": "x"}
    asked.clear()
    answers[:] = ["Video unavailable"]
    with pytest.raises(yt_dlp.utils.DownloadError):
        ytdlp.download("u", env)
    assert asked == ["0.0.0.0"]


OWN, OTHER = "https://rr4---sn-ajhp55-53.googlevideo.com/videoplayback?", "https://rr3---sn-4g5ednly.googlevideo.com/videoplayback?"
QUERY = "expire=1&mn=sn-ajhp55-53%2Csn-4g5ednly&fvip=3&sig=a%3D%3D"


def test_the_other_server_youtube_names():
    assert ytdlp.other_servers(OWN + QUERY) == [OTHER + QUERY]
    for none in ("", "https://cf-media.sndcdn.com/a.mp3?mn=x,y", OWN + "expire=1", OWN + "mn=sn-ajhp55-53&fvip=3", OWN + "mn=sn-ajhp55-53,evil.com/x&fvip=3"):
        assert ytdlp.other_servers(none) == []


@pytest.mark.parametrize("speeds, asked", [
    ({OWN: 5_000_000}, [OWN]),
    ({OWN: 30_000, OTHER: 5_000_000}, [OWN, OTHER]),
    ({OWN: 30_000, OTHER: 20_000}, [OWN, OTHER]),  # (your connection is slow: the last one may take its time)
    ({OWN: "Read timed out.", OTHER: 5_000_000}, [OWN, OTHER]),
])
def test_a_slow_server_is_given_up_for_the_other(env, monkeypatch, speeds, asked):
    """The next file starts at the other one."""
    monkeypatch.setattr(ytdlp, "_slow_places", {})
    seen, clock, stopped = [], [100.0], []

    class FakeYDL:
        def __init__(self, opts):
            self.hooks = opts["progress_hooks"]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def extract_info(self, url, download):
            return {"id": "x", "url": OWN + QUERY}

        def process_info(self, info):
            server = info["url"].removesuffix(QUERY)
            seen.append(server)
            if isinstance(speeds[server], str):
                raise yt_dlp.utils.DownloadError(speeds[server])
            for second in range(20):
                clock[0] += 1
                for hook in self.hooks:
                    hook({"status": "downloading", "downloaded_bytes": second * speeds[server]})
            stopped.append(server)
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(videos.http, "acquire", lambda *a: None)
    monkeypatch.setattr(ytdlp.time, "monotonic", lambda: clock[0])
    assert ytdlp.download("u", env, progress_hooks=[lambda d: None])["id"] == "x"
    assert seen == asked and stopped == asked[-1:]
    seen.clear()
    clock[0] += 60
    ytdlp.download("u", env)
    assert seen[0] == asked[-1]
    clock[0] += ytdlp.SLOW_KEPT + 100
    seen.clear()
    ytdlp.download("u", env)
    assert seen[0] == OWN


def _dead_song(session, env, with_file):
    t, dead = _song(session, title="Magia", artist="Kalafina", vid="dead1", alive=False, video_state="gone", duration=310)
    if with_file:
        _with_file(session, env, t)
    return t, dead


def test_source_window_shows_at_once_and_compares_in_the_background(env, session, monkeypatch):
    """The sources found are shown before any sound is compared; the percentage follows by itself."""
    import threading
    t, _dead = _dead_song(session, env, with_file=True)
    _setup_find(monkeypatch, RESULTS, {"off1": 0.97, "fan1": 0.8, "cover1": 0.6})
    fetch, go, asked = videos.fetch_audio, threading.Event(), []

    def slow(url, cfg, folder):
        asked.append(url.rsplit("=", 1)[1])
        assert go.wait(20)
        return fetch(url, cfg, folder)
    monkeypatch.setattr(videos, "fetch_audio", slow)
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/picker")
        for _ in range(200):
            window = client.get(f"/tracks/{t.id}/picker").text
            if "<audio" in window and asked:
                break
            threading.Event().wait(.05)
        off1 = videos.alternatives(session, t)[0]
        assert off1.external_id == "off1" and asked == ["off1"]  # fetched without pressing play
        sound = f"/tracks/{t.id}/picker/{off1.id}/sound"
        assert "Comparing the sound" in window and sound in window and "Comparing" in client.get(sound).text
        go.set()
        jobs.wait_idle()
        line = client.get(sound).text
        assert "Sounds the same as your audio file (" in line and "hx-get" not in line
    session.expire_all()
    assert sorted(asked) == ["fan1", "off1"] or sorted(asked) == ["cover1", "fan1", "off1"]
    assert all(s.sound_match for s in videos.alternatives(session, t))
    assert preferred_source(session, t).external_id == "dead1"  # nothing is used on its own


def test_without_a_file_only_the_first_source_is_fetched(env, session, monkeypatch):
    t, _dead = _dead_song(session, env, with_file=False)
    _setup_find(monkeypatch, RESULTS, {})
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/picker")
        jobs.wait_idle()
        assert "the song has no audio file" in client.get(f"/tracks/{t.id}/picker").text
    assert [p.stem for p in videos.preview_dir().iterdir()] == ["off1"]


def test_sources_the_song_already_has_come_first(env, session, monkeypatch):
    """After an Undo the source used before is offered again, without a search; not the dead one, nor a wrong one.
    A failed comparison is tried again when the window opens."""
    t, dead = _dead_song(session, env, with_file=True)
    for vid, more in (("vevo", {}), ("gone2", {"alive": False, "video_state": "gone"}), ("wrong", {"rejected": True})):
        session.add(Source(track_id=t.id, external_id=vid, url="https://www.youtube.com/watch?v=" + vid, title=vid,
                           origin="search", replacement=True, **more))
    session.commit()
    _setup_find(monkeypatch, RESULTS, {"vevo": 0.97})

    def no_search(*a):
        raise AssertionError("searched")
    monkeypatch.setattr(videos, "search", no_search)
    with TestClient(app) as client:
        assert "Show alternative sources (1)" in client.get(f"/tracks/{t.id}/row").text
        assert ">vevo<" in client.post(f"/tracks/{t.id}/picker").text
        jobs.wait_idle()
        assert "Sounds the same as your audio file" in client.get(f"/tracks/{t.id}/picker").text
        session.expire_all()
        vevo, = videos.alternatives(session, t)
        vevo.sound_match, vevo.sound_note = None, videos.NOT_COMPARED + ": timed out"
        session.commit()
        client.post(f"/tracks/{t.id}/picker")
        jobs.wait_idle()
        session.expire_all()
        assert vevo.sound_match and not vevo.sound_note
        # An 18+ source (alive, with a reason) is compared too, and keeps its reason
        vevo.sound_match, vevo.video_state, vevo.unavailable_reason = None, "age", "18+: needs cookies"
        session.commit()
        client.post(f"/tracks/{t.id}/picker")
        jobs.wait_idle()
        session.expire_all()
        assert vevo.sound_match and vevo.unavailable_reason == "18+: needs cookies"


def test_choosing_a_source_makes_the_file_from_the_kept_audio(env, session, monkeypatch):
    """The audio of the source window is the full best audio: choosing the source makes the song's file from it
    (converted to the library's format), without a second download."""
    from music_organizer.sources import download
    t, _dead = _song(session, title="Magia", artist="Kalafina", vid="dead1", alive=False, video_state="gone",
                     duration=310)
    new = Source(track_id=t.id, external_id="off1", url="https://www.youtube.com/watch?v=off1", title="Kalafina - Magia",
                 suggested=True)
    session.add(new)
    session.commit()
    videos.preview_dir().mkdir(parents=True, exist_ok=True)
    (videos.preview_dir() / "off1.webm").write_bytes(b"opus audio")
    converted = []

    class Done:
        returncode, stderr = 0, b""

    def fake_ffmpeg(args, **kw):
        converted.append(args)
        make_mp3(Path(args[-1]))
        return Done()
    monkeypatch.setattr(file_types.procs, "run_stoppable", fake_ffmpeg)
    monkeypatch.setattr(download, "ffmpeg_available", lambda cfg: True)
    monkeypatch.setattr(download.yt_dlp, "YoutubeDL", None)  # a second download would fail here
    monkeypatch.setattr(matching, "apply_cover", lambda *a: True)
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/picker/{new.id}/local")
        jobs.wait_idle()
    session.expire_all()
    f = session.exec(select(AudioFile).where(AudioFile.track_id == t.id)).one()
    assert f.path.endswith(".mp3") and (env.library_path / f.path).is_file()
    assert converted and "off1.webm" in converted[0][converted[0].index("-i") + 1]
    # opus wanted: the kept stream is opus, and is copied; another one would be encoded, so a download is needed
    env.audio_format = "opus"
    assert download.usable_preview(new, env).name == "off1.webm"
    (videos.preview_dir() / "off1.webm").rename(videos.preview_dir() / "off1.m4a")
    assert download.usable_preview(new, env) is None


def test_reset_song_goes_back_to_the_imported_video(env, session, monkeypatch):
    """Reset Song: as just imported. The imported video again (in the History), every source found or added since
    is forgotten (suggestions, wrong sources, the chosen one); the file stays."""
    from music_organizer.app import reset_song
    t, own = _song(session, title="Magia", artist="Kalafina", vid="dead1", alive=False, video_state="gone",
                   duration=310)
    _setup_find(monkeypatch, RESULTS, {})
    videos.find_sources(session, t, env)
    first, second = videos.suggestions(session, t)[:2]
    second.rejected = True
    videos.use_source(session, t, first)
    session.commit()
    _with_file(session, env, t)
    f = session.exec(select(AudioFile).where(AudioFile.track_id == t.id)).one()
    f.source_id = first.id
    own.rejected = False
    session.commit()
    monkeypatch.setattr(matching, "apply_cover", lambda *a: True)
    with history.action(session, t, "reset_song"):
        reset_song(session, t)
    session.commit()
    assert [s.external_id for s in session.exec(select(Source).where(Source.track_id == t.id))] == ["dead1", first.external_id]
    assert preferred_source(session, t).id == own.id and not own.replacement
    assert session.get(AudioFile, f.id).source_id == first.id  # the file stays, and where it came from
    last = session.exec(select(ChangeLog).where(ChangeLog.field == "video").order_by(ChangeLog.id.desc())).first()
    assert session.get(history.Action, last.action_id).key == "reset_song" and last.new_value.endswith("(youtube:dead1)")


@pytest.mark.parametrize("messages, state", [
    (["[youtube] This video is unavailable", "No video formats found!", "Requested format is not available"], "gone"),
    (["[youtube] This video is unavailable", "try again later"], ""),
    (["[youtube] This video is unavailable on this device"], ""), (["No video formats found!"], ""), ([], "")])
def test_a_video_youtube_only_calls_unavailable_is_gone(env, session, monkeypatch, messages, state):
    """All it says of an id without a video: deleted long ago, or never one (2026-12-30)."""
    import yt_dlp

    class Stub:
        def __init__(self, opts):
            self.log = opts["logger"]

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def extract_info(self, url, download):
            for m in messages:
                self.log.warning(m)
            return {"id": "gone1", "title": "youtube video #gone1"}
    monkeypatch.setattr(yt_dlp, "YoutubeDL", Stub)
    src = Source(track_id=1, external_id="gone1", url="https://www.youtube.com/watch?v=gone1", title="Song")
    assert videos.check_video(session, src, env) == (state or None)
    assert (src.video_state, src.alive, src.title) == (state, not state, "Song")
    assert src.unavailable_reason == ("This video is unavailable" if state else "")
