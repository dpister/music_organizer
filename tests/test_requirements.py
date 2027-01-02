"""requirements.txt pins what the tests ran with: a package updated here needs its new version there."""
import re
from importlib.metadata import distributions
from pathlib import Path

TEXT = (Path(__file__).parent.parent / "requirements.txt").read_text(encoding="utf-8")
# with yt-dlp, which is updated every day; pip comes with Python
NOT_PINNED = {"yt-dlp", "brotli", "certifi", "charset-normalizer", "idna", "pycryptodomex", "requests", "urllib3", "websockets", "yt-dlp-ejs",
              "pip"}


def _name(text: str) -> str:
    return re.sub(r"[-_.]+", "-", text).lower()


def test_the_pinned_versions_are_the_tested_ones():
    pinned = {_name(n): v for n, v in re.findall(r"^([\w.-]+)(?:\[\w+\])?==(\S+)$", TEXT, re.M)}
    installed = {_name(d.name): d.version for d in distributions(path=[str(Path(__import__("fastapi").__file__).parent.parent)])}
    assert {n: installed.get(n) for n in pinned} == pinned
    assert set(installed) - set(pinned) <= NOT_PINNED  # else a new install gets any version of it
    assert not NOT_PINNED & set(pinned)  # a pin would hold yt-dlp back
