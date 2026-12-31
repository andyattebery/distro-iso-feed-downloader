"""The YAML config, and the four layers that resolve into per-variant `Settings`.

    built-in defaults  ->  defaults:  ->  distros.<distro>:  ->  select["distro:variant"]

Each layer states only what it changes, so a variant node is usually zero or two lines.
Overrides live inline on the node they affect rather than in a separate flat map: in a long
file, everything about `debian:netinst` should read in one place.

Validation is load-time and loud. A typo in a knob name must not silently drop a distro
from the maintained set -- the failure mode of a "helpful" config loader is an archive that
is quietly missing an ISO nobody notices for six months.

One knob is not a preference. `user_agent` is load-bearing (see constants.py): aria2's
default UA gets a 403 from SourceForge, which hosts 21 of the feed's 104 entries. A
browser-shaped UA is worse -- SourceForge serves an HTML page that lands on disk named
`.iso`. So a browser-ish value is warned about rather than silently accepted.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML, YAMLError

from .constants import USER_AGENT
from .models import Transport

log = logging.getLogger(__name__)

KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]*:[a-z0-9][a-z0-9._-]*$")
BROWSER_RE = re.compile(r"mozilla|chrome|safari|edge|firefox", re.I)

# Every knob, with its default. Anything not in here is a typo, and a typo is an error.
BUILTIN: dict[str, Any] = {
    "user_agent": USER_AGENT,
    "preferred_download_method": Transport.HTTP.value,
    "prune": True,
    "torrent": True,
    "gpg": True,
    # Refuse to PLACE an artifact for which zero integrity checks passed. Worked against the
    # real catalogue this bites exactly one entry -- tails:iso, which has no checksum at all,
    # so a GPG key-server blip is the difference between "verified" and "nothing checked it".
    "require_verification": True,
    "max_concurrent_files": 3,  # -j
    "per_host": 1,  # --max-connection-per-server: politeness to donated mirrors
    "segments": 1,  # --split; aria2 defaults to 5, which would segment a donated mirror
    # --lowest-speed-limit. HTTP only -- it does nothing for BitTorrent.
    #
    # This is a HANG detector, not a performance floor, and every time it has been set like a
    # performance floor it has killed a healthy download:
    #
    #   50K -> murdered openSUSE. Their redirector hands out a different mirror each time, and a
    #          slow one legitimately delivers ~17 KB/s (the same URL had served 20 MB/s minutes
    #          earlier).
    #   10K -> murdered antiX, intermittently -- about one run in three. SourceForge redirects to
    #          a fresh mirror per request, and a connection that is still ramping up sits under
    #          10 KB/s for the first few seconds. aria2 aborts with code 5 and, having no other
    #          URI to fall back to, reports "No URI available".
    #
    # A long slow download is *normal* -- a 14 GB image over a domestic link takes hours and must
    # not be killed for it. The only thing worth aborting is a transfer making essentially no
    # progress at all, and 1 KB/s is a much better description of that than 10. Genuinely dead
    # connections are caught sooner and more cheaply by --connect-timeout and --timeout anyway;
    # this exists solely so a trickling socket cannot hold a slot forever.
    "min_speed": "1K",
    "stall_seconds": 1800,  # --bt-stop-timeout    (torrent only; the BT stall-abort)
    "max_retries": 2,  # --max-tries
    "retry_wait": 15,
    "connect_timeout": 15,
}

_TYPES: dict[str, type | tuple[type, ...]] = {
    "user_agent": str,
    "preferred_download_method": str,
    "prune": bool,
    "torrent": bool,
    "gpg": bool,
    "require_verification": bool,
    "max_concurrent_files": int,
    "per_host": int,
    "segments": int,
    "min_speed": str,
    "stall_seconds": int,
    "max_retries": int,
    "retry_wait": int,
    "connect_timeout": int,
}


class ConfigError(ValueError):
    """The config is wrong in a way we refuse to guess our way past."""


@dataclass(frozen=True, slots=True)
class Settings:
    """The fully-resolved knobs for one variant."""

    user_agent: str
    preferred_download_method: str
    prune: bool
    torrent: bool
    gpg: bool
    require_verification: bool
    max_concurrent_files: int
    per_host: int
    segments: int
    min_speed: str
    stall_seconds: int
    max_retries: int
    retry_wait: int
    connect_timeout: int

    @property
    def prefers_torrent(self) -> bool:
        return self.preferred_download_method == Transport.TORRENT


@dataclass(frozen=True, slots=True)
class Config:
    output_dir: Path
    state_dir: Path
    feed_url: str | None
    select: dict[str, Settings]
    hook: tuple[str, ...]

    def settings_for(self, key: str) -> Settings | None:
        return self.select.get(key)


def _check_layer(layer: dict[str, Any], where: str) -> None:
    if unknown := set(layer) - set(BUILTIN):
        raise ConfigError(
            f"{where}: unknown option(s) {sorted(unknown)}. Known options: {sorted(BUILTIN)}"
        )
    for name, value in layer.items():
        want = _TYPES[name]
        # bool is a subclass of int, so a bare isinstance(True, int) would wave through
        # `max_concurrent_files: true`. Check bool first.
        if want is bool:
            if not isinstance(value, bool):
                raise ConfigError(f"{where}: `{name}` must be true or false, got {value!r}")
        elif want is int:
            if isinstance(value, bool) or not isinstance(value, int):
                raise ConfigError(f"{where}: `{name}` must be an integer, got {value!r}")
        elif not isinstance(value, want):
            raise ConfigError(f"{where}: `{name}` must be a string, got {value!r}")

    m = layer.get("preferred_download_method")
    if m is not None and m not in (Transport.HTTP, Transport.TORRENT):
        raise ConfigError(
            f"{where}: `preferred_download_method` must be `http` or `torrent`, got {m!r}"
        )
    if (ua := layer.get("user_agent")) is not None and BROWSER_RE.search(ua):
        log.warning(
            "%s: `user_agent` looks like a browser (%r). SourceForge -- which hosts 21 of the "
            "104 entries -- serves a 141 KB HTML page instead of the ISO to browser agents. "
            "Use a neutral product token.",
            where,
            ua,
        )


def _merge(*layers: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for layer in layers:
        out.update(layer)
    return out


def parse(doc: Any, *, source: str = "config") -> Config:
    if not isinstance(doc, dict):
        raise ConfigError(f"{source}: top level must be a mapping")

    top = {"output_dir", "state_dir", "feed_url", "hook", "defaults", "distros", "select"}
    if unknown := set(doc) - top:
        raise ConfigError(
            f"{source}: unknown top-level key(s) {sorted(unknown)}. Expected: output_dir, "
            f"state_dir, feed_url, hook, defaults, distros, select"
        )

    if "output_dir" not in doc:
        raise ConfigError(f"{source}: `output_dir` is required")
    output_dir = Path(str(doc["output_dir"])).expanduser()
    state_dir = (
        Path(str(doc["state_dir"])).expanduser() if doc.get("state_dir") else output_dir / ".state"
    )

    hook = doc.get("hook", [])
    if "hook" in doc and not (
        isinstance(hook, list) and hook and all(isinstance(arg, str) for arg in hook)
    ):
        raise ConfigError(
            f"{source}: `hook` must be a non-empty list of strings, such as "
            f'["touch", "/hook/request"], got {hook!r}'
        )

    defaults = doc.get("defaults") or {}
    _check_layer(defaults, f"{source}: defaults")

    distros = doc.get("distros") or {}
    if not isinstance(distros, dict):
        raise ConfigError(f"{source}: `distros` must be a mapping")
    for name, layer in distros.items():
        if not isinstance(layer, dict):
            raise ConfigError(f"{source}: distros.{name} must be a mapping")
        _check_layer(layer, f"{source}: distros.{name}")

    select = doc.get("select") or {}
    if not isinstance(select, dict):
        raise ConfigError(f"{source}: `select` must be a mapping of `distro:variant` keys")
    if not select:
        raise ConfigError(f"{source}: `select` is empty -- there is nothing to maintain")

    resolved: dict[str, Settings] = {}
    for key, layer in select.items():
        if not KEY_RE.match(str(key)):
            raise ConfigError(
                f"{source}: {key!r} is not a `distro:variant` key (e.g. `debian:netinst`)"
            )
        layer = layer or {}
        if not isinstance(layer, dict):
            raise ConfigError(f"{source}: select.{key} must be a mapping (use `{{}}` for none)")
        _check_layer(layer, f"{source}: select.{key}")
        distro = str(key).split(":", 1)[0]
        merged = _merge(BUILTIN, defaults, distros.get(distro, {}), layer)
        resolved[str(key)] = Settings(**merged)

    return Config(
        output_dir=output_dir,
        state_dir=state_dir,
        feed_url=doc.get("feed_url"),
        select=resolved,
        hook=tuple(str(arg) for arg in hook),
    )


def load(path: Path) -> Config:
    try:
        text = path.read_text()
    except OSError as e:
        raise ConfigError(f"cannot read config {path}: {e}") from e
    try:
        doc = YAML(typ="rt").load(text)
    except YAMLError as e:
        raise ConfigError(f"{path}: invalid YAML: {e}") from e
    return parse(doc, source=str(path))


def defaults_only() -> Settings:
    """Settings for a stateless one-off on a key that is not in any config."""
    return Settings(**BUILTIN)
