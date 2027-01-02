"""What there is to set up (Settings, Setup; the introduction on the Library page): the programs, and the optional
features with their keys, cookies and sign-in.

Keys are the library's; programs, cookies and the sign-in this computer's (config.COMPUTER_FIELDS), so a feature can be
ready on one computer and not on another.
"""
from __future__ import annotations

from dataclasses import dataclass

from music_organizer.config import Config
from music_organizer.sources import youtube_account
from music_organizer.sources.ytdlp import has_cookies


@dataclass(frozen=True)
class Program:
    key: str        # tools.TOOLS
    about: str
    missing: str    # what the page says without it: "Needed", "Recommended", "Optional"
    found: bool
    newer: str = ""  # the newer version of the downloaded copy in use (tools.look_for_updates)

    @property
    def asked(self) -> bool:
        """The introduction names it."""
        return not self.found and self.missing != "Optional"


@dataclass(frozen=True)
class Step:
    key: str
    name: str
    done: bool
    problem: bool = False  # it was done, but doesn't work any more
    program: bool = False  # a Program: downloaded in the Programs box, its card only shows it


@dataclass(frozen=True)
class Feature:
    """Optional: LibSync works without it."""
    key: str
    name: str
    steps: tuple[Step, ...]

    @property
    def ready(self) -> bool:
        return all(s.done for s in self.steps)

    @property
    def problem(self) -> bool:
        return any(s.problem for s in self.steps)

    @property
    def unfolded(self) -> bool:
        """Its card in Settings is open: begun, or not working any more."""
        return not self.ready and any((s.done or s.problem) and not s.program for s in self.steps)


def programs(tools: dict) -> list[Program]:
    """tools: services.tools.status."""
    def program(key: str, missing: str, about: str) -> Program:
        t = tools[key]
        # (a newer version of a downloaded copy that isn't the one in use doesn't matter)
        return Program(key, about, missing, t["found"], t.get("newer", "") if t.get("downloaded") else "")
    return [
        program("ffmpeg", "Needed", "Makes the audio files of downloads and conversions."),
        # (yt-dlp calls running without Deno outdated, but most videos still download)
        program("deno", "Recommended", "Helps yt-dlp to download from YouTube. Most videos still work without it, 18+ videos don't."),
        program("fpcalc", "Optional", "Makes the fingerprints to recognise songs by their sound."),
    ]


def features(cfg: Config, tools: dict, account: dict | None) -> list[Feature]:
    """tools: services.tools.status; account: youtube_account.account."""
    problem = bool(account and account.get("problem"))
    return [
        Feature("sound", "Recognise songs by their sound", (
            Step("fpcalc", "fpcalc", tools["fpcalc"]["found"], program=True),
            Step("acoustid", "AcoustID key", bool(cfg.acoustid_api_key.strip())))),
        Feature("cookies", "18+ videos and private playlists", (
            Step("deno", "Deno", tools["deno"]["found"], program=True),
            Step("cookies", "YouTube cookies", has_cookies(cfg)))),
        Feature("youtube", "Change your YouTube playlists", (
            Step("client", "Client ID and secret", youtube_account.ready(cfg)),
            Step("sign_in", "Sign-in", account is not None and not problem, problem))),
    ]
