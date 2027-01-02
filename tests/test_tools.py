"""ffmpeg and fpcalc downloads (services/tools.py). GitHub is faked: a release answer and a zip made here."""
import hashlib
import json
import re
import shutil
import zipfile

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from conftest import has_action

from music_organizer.config import Config
from music_organizer.db import session as db_session
from music_organizer.db.models import Job
from music_organizer.metadata import fingerprint
from music_organizer.services import jobs, tools
from music_organizer.sources import ytdlp

FFMPEG_ZIP = "ffmpeg-master-latest-win64-gpl-shared.zip"
FPCALC_ZIP = "chromaprint-fpcalc-1.6.2-windows-x86_64.zip"


class Ctx:
    def __init__(self):
        self.steps = []

    def progress(self, done, total, message=""):
        self.steps.append((done, total, message))


def make_zip(path, files: dict[str, bytes]):
    with zipfile.ZipFile(path, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return path


@pytest.fixture
def github(tmp_path, monkeypatch):
    """A fake GitHub: `release(zip, name=...)` makes it serve that file as the latest release."""
    served = {}

    def release(zip_path, name, digest=None, release_name="Latest"):
        data = zip_path.read_bytes()
        served.update(zip=zip_path, asked=[], api=[], release={"name": release_name, "assets": [
            {"name": "checksums.sha256", "size": 10, "browser_download_url": "https://x/checksums"},
            {"name": name, "size": len(data), "browser_download_url": f"https://github.com/dl/{name}",
             "digest": "sha256:" + hashlib.sha256(data).hexdigest() if digest is None else digest}]})

    def get_json(url, provider, *a, **k):
        assert provider == "github"
        served["api"].append(url)
        return served["release"]

    def download(url, provider, dest, on_progress=None):
        assert provider == "github"
        served["asked"].append(url)
        shutil.copyfile(served["zip"], dest)
        size = served["zip"].stat().st_size
        if on_progress:
            on_progress(size, size)
        return size

    monkeypatch.setattr(tools.http, "get_json", get_json)
    monkeypatch.setattr(tools.http, "download", download)
    monkeypatch.setattr(tools, "runs", lambda exe, version_arg="-version": exe.is_file())
    monkeypatch.setattr(tools.shutil, "which", lambda name: None)  # nothing on PATH
    served["release_fn"] = release
    return served


def ffmpeg_zip(tmp_path, ffmpeg=b"ffmpeg v2"):
    tmp_path.mkdir(exist_ok=True)
    top = "ffmpeg-master-latest-win64-gpl-shared"
    return make_zip(tmp_path / FFMPEG_ZIP, {
        f"{top}/bin/ffmpeg.exe": ffmpeg, f"{top}/bin/ffprobe.exe": b"probe", f"{top}/bin/ffplay.exe": b"play",
        f"{top}/bin/avcodec-62.dll": b"dll", f"{top}/doc/ffmpeg.html": b"doc", f"{top}/LICENSE.txt": b"GPL",
        f"{top}/include/libavcodec/avcodec.h": b"h", "../evil.exe": b"no"})


def test_ffmpeg_is_downloaded_checked_and_found(tmp_path, github):
    github["release_fn"](ffmpeg_zip(tmp_path), FFMPEG_ZIP, release_name="Latest Auto-Build (2026-12-09)")
    cfg = Config()
    assert ytdlp.ffmpeg_available(cfg) is False
    ctx = Ctx()
    message = tools.job_download_tool(ctx, "ffmpeg")
    folder = tools.tools_dir() / "ffmpeg"
    assert github["api"] == ["https://api.github.com/repos/yt-dlp/FFmpeg-Builds/releases/latest"]
    assert github["asked"] == [f"https://github.com/dl/{FFMPEG_ZIP}"]
    assert sorted(p.name for p in folder.iterdir()) == ["avcodec-62.dll", "ffmpeg.exe", "ffprobe.exe",
                                                       tools.VERSION_FILE]  # no ffplay, docs or headers
    assert (folder / "ffmpeg.exe").read_bytes() == b"ffmpeg v2"
    assert sorted(p.name for p in tools.tools_dir().iterdir()) == ["ffmpeg"]  # no zip or half-done folder left
    assert "(Latest Auto-Build (2026-12-09)) downloaded" in message
    assert ctx.steps[0][2] == "Looking up the latest release" and ctx.steps[-1][2] == "Checking the file"
    # found without a restart and without a setting; yt-dlp is told where
    assert ytdlp.ffmpeg_available(cfg) and ytdlp.base_opts(cfg)["ffmpeg_location"] == str(folder)
    status = tools.status(cfg)["ffmpeg"]
    assert status["found"] and status["downloaded"] and status["info"]["release"] == "Latest Auto-Build (2026-12-09)"


def test_ffmpeg_on_path_or_set_in_settings_comes_first(tmp_path, github, monkeypatch):
    github["release_fn"](ffmpeg_zip(tmp_path), FFMPEG_ZIP)
    tools.job_download_tool(Ctx(), "ffmpeg")
    own = tmp_path / "own"
    own.mkdir()
    (own / "ffmpeg.exe").write_bytes(b"x")
    cfg = Config(ffmpeg_location=str(own))
    assert ytdlp.base_opts(cfg)["ffmpeg_location"] == str(own) and not tools.status(cfg)["ffmpeg"]["downloaded"]
    monkeypatch.setattr(tools.shutil, "which", lambda name: "C:/bin/ffmpeg.exe")
    assert "ffmpeg_location" not in ytdlp.base_opts(Config())  # on PATH: yt-dlp finds it itself
    status = tools.status(Config())["ffmpeg"]
    assert status["found"] and not status["downloaded"]


def test_a_newer_download_replaces_the_old_copy(tmp_path, github):
    github["release_fn"](ffmpeg_zip(tmp_path), FFMPEG_ZIP)
    tools.job_download_tool(Ctx(), "ffmpeg")
    github["release_fn"](ffmpeg_zip(tmp_path / "new", ffmpeg=b"ffmpeg v3"), FFMPEG_ZIP)
    tools.job_download_tool(Ctx(), "ffmpeg")
    assert (tools.tools_dir() / "ffmpeg" / "ffmpeg.exe").read_bytes() == b"ffmpeg v3"
    assert sorted(p.name for p in tools.tools_dir().iterdir()) == ["ffmpeg"]


def test_a_file_that_differs_from_its_checksum_is_not_used(tmp_path, github):
    github["release_fn"](ffmpeg_zip(tmp_path), FFMPEG_ZIP, digest="sha256:" + "0" * 64)
    with pytest.raises(tools.ToolError, match="SHA-256 differs"):
        tools.job_download_tool(Ctx(), "ffmpeg")
    assert list(tools.tools_dir().iterdir()) == [] and not ytdlp.ffmpeg_available(Config())


def test_a_file_without_a_checksum_is_not_downloaded(tmp_path, github):
    github["release_fn"](ffmpeg_zip(tmp_path), FFMPEG_ZIP, digest="")
    with pytest.raises(tools.ToolError, match="no SHA-256"):
        tools.job_download_tool(Ctx(), "ffmpeg")
    assert github["asked"] == []


def test_a_failed_new_copy_keeps_the_old_one(tmp_path, github, monkeypatch):
    github["release_fn"](ffmpeg_zip(tmp_path), FFMPEG_ZIP)
    tools.job_download_tool(Ctx(), "ffmpeg")
    github["release_fn"](ffmpeg_zip(tmp_path / "new", ffmpeg=b"broken"), FFMPEG_ZIP)
    monkeypatch.setattr(tools, "runs", lambda exe, version_arg="-version": False)
    with pytest.raises(tools.ToolError, match="does not start"):
        tools.job_download_tool(Ctx(), "ffmpeg")
    assert (tools.tools_dir() / "ffmpeg" / "ffmpeg.exe").read_bytes() == b"ffmpeg v2"


def test_a_release_without_a_file_for_this_computer(tmp_path, github):
    github["release_fn"](ffmpeg_zip(tmp_path), "ffmpeg-master-latest-linux64-gpl.tar.xz")
    with pytest.raises(tools.ToolError, match="no file for this computer"):
        tools.job_download_tool(Ctx(), "ffmpeg")


def test_arm64_gets_the_arm_build(monkeypatch):
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "ARM64")
    monkeypatch.delenv("PROCESSOR_ARCHITEW6432", raising=False)
    assert tools.TOOLS["ffmpeg"].asset_pattern().fullmatch("ffmpeg-master-latest-winarm64-gpl-shared.zip")
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "AMD64")
    assert tools.TOOLS["ffmpeg"].asset_pattern().fullmatch(FFMPEG_ZIP)


def test_fpcalc_is_downloaded_and_found(tmp_path, github):
    github["release_fn"](make_zip(tmp_path / FPCALC_ZIP, {
        "chromaprint-fpcalc-1.6.2-windows-x86_64/fpcalc.exe": b"fp", "chromaprint-fpcalc-1.6.2-windows-x86_64/LICENSE.md": b"L"}),
        FPCALC_ZIP, release_name="v1.6.2")
    assert fingerprint.fpcalc_path() is None
    tools.job_download_tool(Ctx(), "fpcalc")
    exe = tools.tools_dir() / "fpcalc" / "fpcalc.exe"
    assert github["api"] == ["https://api.github.com/repos/acoustid/chromaprint/releases/latest"]
    assert fingerprint.fpcalc_path() == str(exe)
    assert tools.status(Config())["fpcalc"]["downloaded"]
    own = tmp_path / "fpcalc.exe"
    own.write_bytes(b"x")
    assert fingerprint.fpcalc_path(str(tmp_path)) == str(own)  # the setting comes first
    assert fingerprint.fpcalc_path(str(tmp_path / "missing")) is None  # a wrong setting is not overruled


def test_settings_and_banner_offer_the_download_and_start_it(env, tmp_path, github):
    from music_organizer.app import app
    github["release_fn"](ffmpeg_zip(tmp_path), FFMPEG_ZIP)
    with TestClient(app) as client:
        page = client.get("/").text
        assert 'action="/app/download-tool"' in page and has_action(page, "tools_download")
        settings = client.get("/settings?tab=setup").text
        assert settings.count('form="tools" name="name"') == 3  # ffmpeg, fpcalc and Deno
        r = client.post("/app/download-tool", data={"name": "ffmpeg"}, headers={"referer": "http://x/?status=fix"},
                        follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/?status=fix"
        jobs.wait_idle()
        with Session(db_session.get_engine()) as s:
            job = s.exec(select(Job).where(Job.kind == "tool")).one()
        assert job.status == "done" and job.label == "Download ffmpeg"
        page = client.get("/").text
        assert "ffmpeg wasn't found" not in page and 'value="ffmpeg"' not in page  # found now: only fpcalc's line
        settings = client.get("/settings?tab=setup").text
        assert "Downloaded by LibSync" in settings and has_action(settings, "tool_update")
        assert client.post("/app/download-tool", data={"name": "nothing"}).status_code == 404


class FakeAnswer:
    """What urlopen gives: read() in pieces, Content-Length."""
    def __init__(self, data: bytes):
        self.data, self.headers = data, {"Content-Length": str(len(data))}

    def read(self, n):
        piece, self.data = self.data[:n], self.data[n:]
        return piece

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_http_download_writes_the_file_in_pieces_and_counts_one_call(tmp_path, monkeypatch):
    from music_organizer.metadata import http
    sent = []
    monkeypatch.setattr(http, "CHUNK", 4)
    monkeypatch.setattr(http.urllib.request, "urlopen",
                        lambda req, timeout: sent.append((req.full_url, req.headers)) or FakeAnswer(b"0123456789"))
    seen = []
    before = http.status_report()
    n = http.download("https://github.com/dl/x.zip", "github", tmp_path / "x.zip", lambda d, t: seen.append((d, t)))
    assert n == 10 and (tmp_path / "x.zip").read_bytes() == b"0123456789"
    assert seen == [(4, 10), (8, 10), (10, 10)]
    assert sent[0][1]["User-agent"] == http.UA
    row = next(r for r in http.status_report() if r["provider"] == "github")
    assert row["today"] == next(r for r in before if r["provider"] == "github")["today"] + 1 and row["state"] == "up"


def test_http_download_stops_when_the_job_is_stopped(tmp_path, monkeypatch):
    from music_organizer.metadata import http
    monkeypatch.setattr(http, "CHUNK", 4)
    monkeypatch.setattr(http.urllib.request, "urlopen", lambda req, timeout: FakeAnswer(b"0123456789"))

    def stop(done, total):
        raise jobs.JobCancelled
    with pytest.raises(jobs.JobCancelled):
        http.download("https://github.com/dl/x.zip", "github", tmp_path / "x.zip", stop)
    assert not http.is_down("github")  # stopping is not a failure of GitHub


def _intro(page):
    return page[page.index('id="intro"'):page.index("The five parts")]


def test_what_is_set_up(env):
    from music_organizer.app import app
    from music_organizer.config import load_config
    from music_organizer.services import setup
    from music_organizer.sources import youtube_account

    def state():
        c = load_config()
        return {f.key: f for f in setup.features(c, found, youtube_account.account(c))}
    found = {name: {"found": False} for name in tools.TOOLS}
    assert [(p.key, p.missing, p.asked) for p in setup.programs(found)] == [
        ("ffmpeg", "Needed", True), ("deno", "Recommended", True), ("fpcalc", "Optional", False)]
    found = {name: {"found": True, "newer": "v2", "downloaded": name == "deno"} for name in tools.TOOLS}
    assert not any(p.asked for p in setup.programs(found))
    assert [p.key for p in setup.programs(found) if p.newer] == ["deno"]  # your own copies aren't LibSync's to update
    assert not any(f.ready or f.unfolded for f in state().values())  # a program alone opens no card
    with TestClient(app) as client:
        client.post("/settings", data={"acoustid_api_key": "K", "google_client_id": "ID", "google_client_secret": "S"})
        assert state()["sound"].ready and not state()["youtube"].ready and state()["youtube"].unfolded
        youtube_account._save({"client_id": "ID", "refresh_token": "RT"})
        assert state()["youtube"].ready
        youtube_account._save({"client_id": "ID", "refresh_token": "RT", "problem": "ended", "ended": True})
        assert state()["youtube"].problem and state()["youtube"].unfolded
        html = client.get("/settings/setup-state").text
        assert "Not working" in html and html.count("hx-swap-oob") == 3 * 2 + 3 + 4  # programs, cards, their own steps
        page = client.get("/settings").text
        for part in re.findall(r'hx-swap-oob|id="(setup-[\w-]+)"', html):
            assert not part or page.count(f'id="{part}"') == 1, part


def _have(name, release, day):
    folder = tools.tools_dir() / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / tools.TOOLS[name].exe).write_bytes(b"x")
    (folder / tools.VERSION_FILE).write_text(json.dumps({"release": release, "date": day}), "utf-8")


def test_a_newer_version_of_a_downloaded_program_is_offered(env, monkeypatch):
    """Asked once a week, only for copies LibSync downloaded; what didn't answer is asked again. Nothing is downloaded."""
    from datetime import date, timedelta

    from music_organizer.app import app
    monkeypatch.setattr(tools.shutil, "which", lambda name: None)
    today = date.today()
    day = lambda n: (today - timedelta(days=n)).isoformat()  # noqa: E731
    asked, down = [], ["fpcalc"]
    latest = {"ffmpeg": "Auto-Build new", "fpcalc": "v2", "deno": "v3.1"}

    def asset(tool):
        asked.append(tool.name)
        if tool.name in down:
            raise OSError("offline")
        return latest[tool.name], {"updated_at": day(0) + "T10:00:00Z"}
    monkeypatch.setattr(tools, "latest_asset", asset)
    assert not tools.updates_due()  # nothing downloaded: nobody is asked
    _have("deno", "v3.0", day(20)), _have("fpcalc", "v2", day(20)), _have("ffmpeg", "Auto-Build old", day(20))
    assert tools.updates_due()
    tools.look_for_updates()
    assert sorted(asked) == ["deno", "ffmpeg", "fpcalc"] and tools.updates_due()  # fpcalc didn't answer
    down.clear()
    tools.look_for_updates()
    assert not tools.updates_due()
    assert [tools.update_of(n) for n in ("deno", "fpcalc", "ffmpeg")] == ["v3.1", "", ""]  # (a build 20 days newer: no)
    with TestClient(app) as client:
        page = client.get("/settings").text
        assert "New: v3.1" in page and page.count(">Update available<") == 1
        assert ">Update available<" in client.get("/settings/setup-state").text
        assert "Updates are available" in client.get("/").text
        _have("deno", "v3.1", day(0))  # updated
        assert "Updates are available" not in client.get("/").text
    _have("ffmpeg", "Auto-Build old", day(100))
    assert tools.update_of("ffmpeg") == "Auto-Build new"
    _have("deno", "v3.1", day(0))  # downloaded
    assert tools.update_of("deno") == ""
    known = json.loads(tools._known_path().read_text("utf-8"))
    tools.write_json(tools._known_path(), known | {"looked": day(7)})
    assert tools.updates_due()
    _have("deno", "v3.2", day(1))  # downloaded after the last look, when a newer one was out
    assert tools.update_of("deno") == ""


def test_the_library_page_names_what_is_missing(env, monkeypatch):
    """Needed and recommended programs are the introduction's first step; what is optional is one line, without a banner."""
    from music_organizer.app import app
    monkeypatch.setattr(tools.shutil, "which", lambda name: None)
    with TestClient(app) as client:
        page = client.get("/").text
        assert "ffmpeg (needed) and Deno (recommended)" in _intro(page) and "ffmpeg and Deno weren't found" in page
        assert re.findall(r"#setup-(\w+)", _intro(page)) == ["programs", "sound", "cookies", "youtube"]
        assert "fpcalc wasn't found" not in page and client.get("/settings").text.count('form="tools" name="name"') == 3
        monkeypatch.setattr(tools.shutil, "which", lambda name: f"C:/bin/{name}.exe")
        assert "<strong>Set up</strong>" not in _intro(client.get("/").text)


def test_the_banner_for_ffmpeg_and_deno(env, monkeypatch):
    from music_organizer.app import app
    from music_organizer.config import load_config
    have, sent = set(), []
    monkeypatch.setattr(tools.shutil, "which", lambda name: f"C:/bin/{name}.exe" if name in have else None)
    monkeypatch.setattr(jobs, "submit", lambda kind, label, *a, **k: sent.append(label))
    with TestClient(app) as client:
        page = client.get("/").text
        assert "ffmpeg and Deno weren't found" in page and has_action(page, "tools_download") and "close-deno-banner" not in page
        assert "GitHub" not in page and " MB" not in page
        client.post("/app/download-tool", data={"name": ["ffmpeg", "deno"]})
        assert sent == ["Download ffmpeg", "Download deno"]
        have.add("deno")
        page = client.get("/").text
        assert "ffmpeg wasn't found" in page and "close-deno-banner" not in page and not has_action(page, "tools_download")
        have.clear(), have.add("ffmpeg")
        page = client.get("/").text
        assert "Deno wasn't found" in page and "downloads won't work" not in page and "close-deno-banner" in page
        r = client.post("/app/close-deno-banner", headers={"referer": "http://x/?status=fix"}, follow_redirects=False)
        assert r.headers["location"] == "/?status=fix" and load_config().deno_banner_closed
        assert "Deno wasn't found" not in client.get("/").text
        have.clear()  # ffmpeg missing: always told
        assert "ffmpeg and Deno weren't found" in client.get("/").text


def test_the_banner_for_a_failing_ytdlp_update(env, monkeypatch):
    from music_organizer import app as app_module, ytdlp_update
    with TestClient(app_module.app) as client:
        assert "yt-dlp couldn't be updated" not in client.get("/").text
        monkeypatch.setattr(ytdlp_update, "banner", lambda: True)
        page = client.get("/").text
        assert "yt-dlp couldn't be updated" in page and "setup.bat" in page
        monkeypatch.setattr(app_module.connection, "banner", lambda: True)
        assert "yt-dlp couldn't be updated" not in client.get("/").text  # no wonder: no connection


def test_no_banner_when_both_are_found(env, monkeypatch):
    from music_organizer.app import app
    monkeypatch.setattr(tools.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    with TestClient(app) as client:
        page = client.get("/").text
    assert "wasn't found" not in page
