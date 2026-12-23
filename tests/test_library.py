import io
import os

import pytest
from mutagen.id3 import ID3
from PIL import Image
from sqlmodel import select

from conftest import make_mp3
from music_organizer.db.models import AudioFile, ChangeLog, Track
from music_organizer.export.playlists import M3U_MARKER, export_all
from music_organizer.importers.youtube_playlist import import_entries
from music_organizer.metadata.covers import COVER_SIZE, normalize_cover
from music_organizer.metadata.tagger import render_relative_path, sanitize_component
from music_organizer.services import history, videos
from music_organizer.services.edits import EditError, set_field
from music_organizer.services.library import add_to_playlist, create_playlist, delete_playlist, sync_track_file


def add_track_with_file(session, cfg, **fields):
    t = Track(**fields)
    session.add(t)
    session.flush()
    rel = f"incoming/{t.id}.mp3"
    make_mp3(cfg.library_path / rel)
    session.add(AudioFile(track_id=t.id, path=rel, format="mp3"))
    session.flush()
    sync_track_file(session, t, cfg)
    session.commit()
    return t


# ---------- naming ----------

def test_sanitize_component():
    assert sanitize_component('AC/DC: "Back" <In> Black?') == "AC_DC_ _Back_ _In_ Black_"
    assert sanitize_component("con") == "_con"
    assert sanitize_component("  trailing dots... ") == "trailing dots"
    assert sanitize_component("") == "Unknown"


def test_render_path_uses_series_and_variant_suffix(env):
    t = Track(id=1, title="Gurenge", artist="LiSA", series="Demon Slayer", category="Anime", variant="nightcore")
    assert render_relative_path(t, env, "mp3").as_posix() == "Anime/Demon Slayer/LiSA - Gurenge (Nightcore).mp3"
    t2 = Track(id=2, title="Lemon", artist="", category="Music")
    assert render_relative_path(t2, env, "m4a").as_posix() == "Music/Unknown Artist/Unknown Artist - Lemon.m4a"


# ---------- files + tags ----------

def test_sync_moves_file_and_writes_tags(env, session):
    t = add_track_with_file(session, env, title="Believer", artist="Imagine Dragons", category="Music")
    f = session.exec(select(AudioFile)).one()
    assert f.path == "Music/Imagine Dragons/Imagine Dragons - Believer.mp3"
    assert not (env.library_path / "incoming").exists()  # empty folder cleaned up
    tags = ID3(env.library_path / f.path)
    assert tags["TIT2"].text == ["Believer"]
    assert tags["TPE1"].text == ["Imagine Dragons"]

    set_field(session, t, "title", "Believer (Live)")
    sync_track_file(session, t, env)
    session.commit()
    assert f.path.endswith("Imagine Dragons - Believer (Live).mp3")
    assert (env.library_path / f.path).exists()


def test_two_tracks_same_name_do_not_collide(env, session):
    a = add_track_with_file(session, env, title="Song", artist="X")
    b = add_track_with_file(session, env, title="Song", artist="X")
    paths = sorted(f.path for f in session.exec(select(AudioFile)))
    assert paths == ["Music/X/X - Song [2].mp3", "Music/X/X - Song.mp3"]
    assert a.id != b.id


# ---------- locks + history ----------

def test_manual_edit_locks_field_and_automation_skips_it(session):
    t = Track(title="Old")
    session.add(t)
    session.flush()
    assert set_field(session, t, "title", "Mine", origin="manual")
    assert "title" in t.locked_fields
    assert not set_field(session, t, "title", "Robot guess", origin="enrich")
    assert t.title == "Mine"
    assert set_field(session, t, "artist", "Robot", origin="enrich")  # unlocked field still updates


def test_undo(session):
    t = Track(title="A")
    session.add(t)
    session.flush()
    set_field(session, t, "title", "B")
    change = session.exec(select(ChangeLog)).one()
    act = session.get(history.Action, change.action_id)
    history.undo(session, act)
    assert t.title == "A" and t.hinted_fields == [] and t.locked_fields == []  # the lock of the edit went with it
    with pytest.raises(history.UndoError):
        history.undo(session, act)


def test_invalid_variant_rejected(session):
    t = Track(title="A")
    session.add(t)
    session.flush()
    with pytest.raises(EditError):
        set_field(session, t, "variant", "chipmunk")


# ---------- import ----------

def _entry(vid, title, channel="chan", duration=200):
    return {"id": vid, "title": title, "channel": channel, "duration": duration, "thumbnails": []}


def test_import_dedupes_and_snapshots_and_detects_dead(env, session):
    pl1 = create_playlist(session, "Anime")
    pl2 = create_playlist(session, "Gym")
    session.commit()
    entries = [_entry("aaa", "LiSA - Gurenge (Official Video)"), _entry("bbb", "[Deleted video]", duration=None)]
    r1 = import_entries(session, env, entries, pl1, fetch_covers=False)
    assert (r1.new_tracks, r1.unavailable) == (2, ["bbb"])

    # Same video in a second playlist: reused, not duplicated.
    r2 = import_entries(session, env, [_entry("aaa", "LiSA - Gurenge (Official Video)")], pl2, fetch_covers=False)
    assert (r2.new_tracks, r2.existing_tracks) == (0, 1)
    assert len(session.exec(select(Track)).all()) == 2

    # Later the video is deleted: the snapshot keeps the real title, and it's reported.
    r3 = import_entries(session, env, [_entry("aaa", "[Deleted video]", duration=None)], pl1, fetch_covers=False)
    assert r3.newly_dead == ["LiSA - Gurenge"]
    t = session.exec(select(Track).where(Track.title == "Gurenge")).one()
    assert videos.dead_now(session, t)


def test_import_never_overwrites_manual_edits(env, session):
    pl = create_playlist(session, "P")
    session.commit()
    import_entries(session, env, [_entry("ccc", "Some - Thing")], pl, fetch_covers=False)
    t = session.exec(select(Track)).one()
    set_field(session, t, "title", "My Title")
    session.commit()
    import_entries(session, env, [_entry("ccc", "Some - Thing (new title on YouTube)")], pl, fetch_covers=False)
    session.refresh(t)
    assert t.title == "My Title"


# ---------- playlists export ----------

def test_export_m3u_and_tags(env, session, tmp_path):
    a = add_track_with_file(session, env, title="Gurenge", artist="LiSA", series="Demon Slayer", category="Anime")
    b = add_track_with_file(session, env, title="Lemon", artist="Kenshi Yonezu")
    anime = create_playlist(session, "Anime")
    mix = create_playlist(session, "Mix: Best?")
    for pl, t in [(anime, a), (mix, b), (mix, a)]:
        add_to_playlist(session, pl.id, t.id)
    session.commit()

    report = export_all(session, env)
    assert report.playlists_written == 2 and report.missing_files == 0

    m3u = (env.library_path / "Mix_ Best_.m3u").read_text(encoding="utf-8").splitlines()
    assert m3u[:2] == ["#EXTM3U", M3U_MARKER]
    assert m3u[4] == "Music/Kenshi Yonezu/Kenshi Yonezu - Lemon.mp3"
    assert m3u[6] == "Anime/Demon Slayer/LiSA - Gurenge.mp3"

    tags = ID3(env.library_path / "Anime/Demon Slayer/LiSA - Gurenge.mp3")
    assert tags["TXXX:PLAYLISTS"].text == ["Anime; Mix: Best?"]

    # Removing a playlist removes its m3u (only files we created).
    (env.library_path / "my own.m3u").write_text("#EXTM3U\nsomething.mp3\n", encoding="utf-8")
    delete_playlist(session, mix)
    session.commit()
    report = export_all(session, env)
    assert report.stale_removed == ["Mix_ Best_.m3u"]
    assert (env.library_path / "my own.m3u").exists()


def test_export_replaces_old_m3u8_and_keeps_your_files(env, session):
    env.playlist_dir = "lists"
    t = add_track_with_file(session, env, title="Lemon", artist="Kenshi Yonezu")
    add_to_playlist(session, create_playlist(session, "Mix").id, t.id)
    session.commit()
    lists = env.library_path / "lists"
    lists.mkdir(parents=True)
    (lists / "Mix.m3u8").write_text(f"#EXTM3U\n{M3U_MARKER}\n", encoding="utf-8")  # an earlier version's
    (lists / "other.m3u8").write_text("#EXTM3U\nsong.mp3\n", encoding="utf-8")

    for _ in range(2):  # the second run writes the same file again
        export_all(session, env)
        assert {p.name for p in lists.iterdir()} == {"Mix.m3u", "other.m3u8"}
    assert (lists / "Mix.m3u").read_text(encoding="utf-8").splitlines()[-1] == \
        "../Music/Kenshi Yonezu/Kenshi Yonezu - Lemon.mp3"


# ---------- covers ----------

def test_cover_trims_letterbox_and_squares():
    img = Image.new("RGB", (1280, 720), "black")
    img.paste(Image.new("RGB", (1280, 540), (200, 40, 40)), (0, 90))  # 90px black bars top/bottom
    buf = io.BytesIO()
    img.save(buf, "JPEG")
    out = Image.open(io.BytesIO(normalize_cover(buf.getvalue())))
    assert out.size == (COVER_SIZE, COVER_SIZE)
    r, g, b = out.getpixel((500, 5))  # top edge should be picture, not black bar
    assert r > 150


def test_cover_download_takes_the_first_real_image(monkeypatch):
    from music_organizer.metadata import covers
    from music_organizer.metadata.http import LimitReached
    served = {"https://a/max.jpg": b"x" * 1000,  # YouTube's tiny placeholder for a size it doesn't have
              "https://a/sd.jpg": OSError("404"), "https://a/hq.jpg": b"j" * 5000}
    asked = []

    def get_bytes(url, provider, **_k):
        asked.append((url, provider))
        answer = served[url]
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(covers, "get_bytes", get_bytes)
    assert covers.fetch_image(["", *served]) == b"j" * 5000
    assert [u for u, _p in asked] == list(served) and {p for _u, p in asked} == {"images"}
    served["https://a/max.jpg"] = LimitReached("images")  # the day's budget is used: no more tries
    asked.clear()
    assert covers.fetch_image(list(served)) is None and len(asked) == 1
    assert covers.youtube_thumbnail_urls("abc")[0] == "https://i.ytimg.com/vi/abc/maxresdefault.jpg"


def test_cover_is_saved_by_song(tmp_path):
    from music_organizer.metadata.covers import save_cover
    assert save_cover(tmp_path, 7, b"jpeg") == "covers/7.jpg"
    assert (tmp_path / "covers" / "7.jpg").read_bytes() == b"jpeg"


def test_export_skips_missing_files_and_rewrites_tags_only_when_playlists_change(env, session):
    from music_organizer.db.models import Source
    t = add_track_with_file(session, env, title="Lemon", artist="Kenshi Yonezu")
    gone = add_track_with_file(session, env, title="Gone", artist="X")
    session.add(Source(track_id=t.id, platform="youtube", external_id="abc", url="u", duration=176.4))
    pl = create_playlist(session, "Mix")
    for song in (t, gone):
        add_to_playlist(session, pl.id, song.id)
    session.commit()
    (env.library_path / session.exec(select(AudioFile).where(AudioFile.track_id == gone.id)).one().path).unlink()
    report = export_all(session, env)
    assert (report.entries_written, report.missing_files, report.tags_updated) == (1, 1, 1)
    m3u = (env.library_path / "Mix.m3u").read_text(encoding="utf-8").splitlines()
    assert m3u[3] == "#EXTINF:176,Kenshi Yonezu - Lemon"  # the video's length, whole seconds
    assert export_all(session, env).tags_updated == 0  # nothing changed: no file is written again


def test_entry_without_title_is_imported_as_unavailable(env, session):
    pl = create_playlist(session, "P")
    session.commit()
    r = import_entries(session, env, [{"id": "EuJ6UR_pD5s", "title": None, "thumbnails": []}], pl, fetch_covers=False)
    t = session.exec(select(Track)).one()
    assert r.unavailable == ["EuJ6UR_pD5s"] and t.title == "Unavailable video (EuJ6UR_pD5s)"


@pytest.mark.parametrize("fields, category, template, expected", [
    (dict(title="Shelter (Zedd Remix)", artist="Porter Robinson, Zedd", variant="remix"), "Music", "",
     "Porter Robinson - Shelter (Zedd Remix)"),
    (dict(title="Shelter", artist="Porter Robinson", variant="remix"), "Music", "", "Porter Robinson - Shelter (Remix)"),
    (dict(title="Gurenge", artist="LiSA", variant="nightcore"), "Music", "", "LiSA - Gurenge (Nightcore)"),
    (dict(title="Resurrections", artist="Lena Raine", series="Celeste"), "Game", "", "Celeste - Resurrections"),
    (dict(title="Resurrections", artist="Lena Raine", series=""), "Game", "", "Lena Raine - Resurrections"),
    (dict(title="Gurenge", artist="LiSA", series="Kimetsu no Yaiba", theme="OP1"), "Anime",
     "{main_artist} - {title} ({series} {theme})", "LiSA - Gurenge (Kimetsu no Yaiba OP1)"),
    (dict(title="Lemon", artist="Kenshi Yonezu", series="", theme=""), "Anime",
     "{main_artist} - {title} ({series} {theme})", "Kenshi Yonezu - Lemon"),
])
def test_file_name_templates(env, fields, category, template, expected):
    if template:
        env.filename_templates = {**env.filename_templates, category: template}
    t = Track(id=1, category=category, **fields)
    assert render_relative_path(t, env, "mp3").stem == expected


def test_empty_folder_template_puts_files_in_the_library_folder(env):
    env.folder_template = ""
    t = Track(id=1, title="Lemon", artist="Kenshi Yonezu")
    assert render_relative_path(t, env, "mp3").as_posix() == "Kenshi Yonezu - Lemon.mp3"


def test_parser_fills_info_field():
    from music_organizer.metadata.title_parser import parse_title
    assert parse_title("Naruto Shippuden Opening 16 | Silhouette").theme == "OP16"
    assert parse_title("Megalovania (Undertale OST)").theme == "OST"
    assert parse_title("LiSA - Gurenge").theme == ""


def test_a_not_found_answer_does_not_pause_the_provider(monkeypatch):
    """A 404 ("no such anime") is an answer; only outages and "too many requests" pause a provider."""
    import urllib.error

    from music_organizer.metadata import http

    def fail(code):
        def _fetch(*a, **k):
            raise urllib.error.HTTPError("u", code, "x", {}, None)
        return _fetch

    http.reset()
    monkeypatch.setattr(http, "_fetch", fail(404))
    with pytest.raises(urllib.error.HTTPError):
        http.get_bytes("u", "anilist")
    assert not http._down_until.get("anilist") and not http.is_down("anilist")
    monkeypatch.setattr(http, "_fetch", fail(500))
    with pytest.raises(urllib.error.HTTPError):
        http.get_bytes("u", "anilist")
    assert http._down_until.get("anilist") and http.is_down("anilist")
    http.reset()
    assert http._retry_after(urllib.error.HTTPError("u", 429, "x", {"Retry-After": "60"}, None), 1.5) == 60
