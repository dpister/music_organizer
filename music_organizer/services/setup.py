"""What there is to set up, by what it makes possible (Settings, Setup; the introduction on the Library page).

A feature is ready when all its steps are done. Keys are the library's, programs, cookies and the sign-in this
computer's (config.COMPUTER_FIELDS), so a feature can be ready on one computer and not on another.
"""
from __future__ import annotations

from dataclasses import dataclass

from music_organizer.config import Config
from music_organizer.sources import youtube_account
from music_organizer.sources.ytdlp import has_cookies


@dataclass(frozen=True)
class Step:
    key: str
    name: str
    done: bool
    problem: bool = False  # it was done, but doesn't work any more
    here: bool = True      # only on this computer (else: in the library)
    recommended: bool = False  # the feature works without it
    update: bool = False       # there is a newer version (tools.look_for_updates)


@dataclass(frozen=True)
class Feature:
    key: str
    name: str
    steps: tuple[Step, ...]
    optional: bool = True
    not_needed: bool = False  # you said so (Config.setup_not_needed)

    @property
    def ready(self) -> bool:
        return all(s.done or s.recommended for s in self.steps)

    @property
    def complete(self) -> bool:
        """Also what is only recommended."""
        return all(s.done for s in self.steps)

    @property
    def can_skip(self) -> bool:
        """"Not needed" is offered: nothing that is left is necessary."""
        return not self.complete and (self.optional or self.ready)

    @property
    def problem(self) -> bool:
        return any(s.problem for s in self.steps)

    @property
    def started(self) -> bool:
        return any(s.done or s.problem for s in self.steps)

    @property
    def update(self) -> bool:
        return any(s.update for s in self.steps)

    @property
    def asks(self) -> bool:
        """Still to do: the introduction names it."""
        return not self.complete and not (self.not_needed and self.can_skip)

    @property
    def unfolded(self) -> bool:
        """Its card in Settings is open: needed, begun, or not working any more."""
        return self.asks and (not self.optional or self.started)


def features(cfg: Config, tools: dict, account: dict | None) -> list[Feature]:
    """tools: services.tools.status; account: youtube_account.account."""
    def feature(key: str, name: str, *steps: Step, optional: bool = True) -> Feature:
        return Feature(key, name, steps, optional, key in cfg.setup_not_needed)

    def newer(name: str) -> bool:  # (a newer version of a copy that isn't the one in use doesn't matter)
        return bool(tools[name].get("downloaded") and tools[name].get("newer"))

    problem = bool(account and account.get("problem"))
    return [
        # (yt-dlp calls running without Deno outdated, but most videos still download)
        feature("download", "Download songs", Step("ffmpeg", "ffmpeg", tools["ffmpeg"]["found"], update=newer("ffmpeg")),
                Step("deno", "Deno", tools["deno"]["found"], recommended=True, update=newer("deno")), optional=False),
        feature("sound", "Recognise songs by their sound",
                Step("fpcalc", "fpcalc", tools["fpcalc"]["found"], update=newer("fpcalc")),
                Step("acoustid", "AcoustID key", bool(cfg.acoustid_api_key.strip()), here=False)),
        feature("cookies", "18+ videos and private playlists",
                Step("cookies", "YouTube cookies", has_cookies(cfg)),
                Step("signed_in_deno", "Deno", tools["deno"]["found"])),
        feature("youtube", "Change your YouTube playlists",
                Step("client", "Client ID and secret", youtube_account.ready(cfg), here=False),
                Step("sign_in", "Sign-in", account is not None and not problem, problem)),
    ]


KEYS = ("download", "sound", "cookies", "youtube")
