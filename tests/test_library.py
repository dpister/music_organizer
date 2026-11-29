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
from music_organizer.services.edits import EditError, set_field, undo_change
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


def test_frozen_track_blocks_all_automatic_changes(session):
    t = Track(title="A", locked=True)
    session.add(t)
    session.flush()
    assert not set_field(session, t, "artist", "B", origin="enrich")


def test_undo(session):
    t = Track(title="A")
    session.add(t)
    session.flush()
    set_field(session, t, "title", "B")
    change = session.exec(select(ChangeLog)).one()
    undo_change(session, change.id)
    assert t.title == "A"
    with pytest.raises(EditError):
        undo_change(session, change.id)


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
    assert t.needs_review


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

def test_export_m3u_tags_and_hardlink_view(env, session, tmp_path):
    env.folder_view_root = str(tmp_path / "Folder View")
    a = add_track_with_file(session, env, title="Gurenge", artist="LiSA", series="Demon Slayer", category="Anime")
    b = add_track_with_file(session, env, title="Lemon", artist="Kenshi Yonezu")
    anime = create_playlist(session, "Anime")
    mix = create_playlist(session, "Mix: Best?")
    for pl, t in [(anime, a), (mix, b), (mix, a)]:
        add_to_playlist(session, pl.id, t.id)
    session.commit()

    report = export_all(session, env)
    assert report.playlists_written == 2 and report.missing_files == 0

    m3u = (env.library_path / "Mix_ Best_.m3u8").read_text(encoding="utf-8").splitlines()
    assert m3u[:2] == ["#EXTM3U", M3U_MARKER]
    assert m3u[4] == "Music/Kenshi Yonezu/Kenshi Yonezu - Lemon.mp3"
    assert m3u[6] == "Anime/Demon Slayer/LiSA - Gurenge.mp3"

    tags = ID3(env.library_path / "Anime/Demon Slayer/LiSA - Gurenge.mp3")
    assert tags["TXXX:PLAYLISTS"].text == ["Anime; Mix: Best?"]

    # Hardlinks: one copy on disk, playlist order preserved in file names.
    view = tmp_path / "Folder View" / "Mix_ Best_"
    names = sorted(p.name for p in view.iterdir())
    assert names == ["001 - Kenshi Yonezu - Lemon.mp3", "002 - LiSA - Gurenge.mp3"]
    assert os.stat(view / names[1]).st_nlink >= 2

    # Removing a playlist removes its m3u8 (only files we created).
    (env.library_path / "my own.m3u8").write_text("#EXTM3U\nsomething.mp3\n", encoding="utf-8")
    delete_playlist(session, mix)
    session.commit()
    report = export_all(session, env)
    assert report.stale_removed == ["Mix_ Best_.m3u8"]
    assert (env.library_path / "my own.m3u8").exists()


def test_folder_view_refuses_foreign_folder(env, session, tmp_path):
    foreign = tmp_path / "Mine"
    foreign.mkdir()
    (foreign / "important.txt").write_text("x")
    env.folder_view_root = str(foreign)
    create_playlist(session, "P")
    session.commit()
    report = export_all(session, env)
    assert report.folder_view.startswith("skipped")
    assert (foreign / "important.txt").exists()


def test_folder_view_inside_library_rejected(env):
    env.folder_view_root = str(env.library_path / "Views")
    assert any("outside the library" in e for e in env.validate())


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
