"""Finding aria2c, and installing it if it isn't there.

Tiered, and the last tier is an honest failure rather than a clever one.

1. It's on PATH. Use it.
2. A system package manager. This is the *trustworthy* path: the package is signed by the
   distribution, and the user already trusts that distribution to ship their kernel.
3. An official upstream binary -- but **aria2 publishes prebuilt binaries only for Windows
   and Android**. There is no official macOS or Linux binary, only a source tarball.
4. Fail, and print the exact command to run.

There is deliberately no fallback to a third-party static build. This program's entire job
is verifying that ISOs are what they claim to be; downloading an unverified-provenance
binary from a stranger's GitHub account, and then trusting *it* to do the verifying, would
make the whole exercise theatre. If there is no package manager, we say so and stop.
"""

from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess

log = logging.getLogger(__name__)

# Ordered: the first package manager found wins.
MANAGERS: list[tuple[str, list[str]]] = [
    ("brew", ["brew", "install", "aria2"]),
    ("apt-get", ["apt-get", "install", "-y", "aria2"]),
    ("dnf", ["dnf", "install", "-y", "aria2"]),
    ("pacman", ["pacman", "-S", "--noconfirm", "aria2"]),
    ("zypper", ["zypper", "--non-interactive", "install", "aria2"]),
    ("apk", ["apk", "add", "aria2"]),
    ("winget", ["winget", "install", "-e", "--id", "aria2.aria2"]),
    ("choco", ["choco", "install", "-y", "aria2"]),
    ("scoop", ["scoop", "install", "aria2"]),
]

# Homebrew refuses to run under sudo, and Windows package managers don't use it.
NO_SUDO = {"brew", "winget", "choco", "scoop"}


class Aria2Missing(Exception):
    """aria2c is not installed and we could not install it."""


def find() -> str | None:
    return shutil.which("aria2c")


def _command() -> tuple[str, list[str]] | None:
    for name, cmd in MANAGERS:
        if shutil.which(name):
            if name not in NO_SUDO and os.geteuid() != 0 and shutil.which("sudo"):
                return name, ["sudo", *cmd]
            return name, cmd
    return None


def _manual_hint() -> str:
    system = platform.system()
    if system == "Darwin":
        return "brew install aria2"
    if system == "Windows":
        return "winget install -e --id aria2.aria2"
    return "apt-get install aria2   (or your distribution's equivalent)"


def ensure(*, allow_install: bool = True) -> str:
    """Return a path to aria2c, installing it if necessary. Raises Aria2Missing if it can't."""
    if path := find():
        return path

    if not allow_install:
        raise Aria2Missing(
            f"aria2c is not installed and --no-install-aria2 was given. Install it with:\n"
            f"    {_manual_hint()}"
        )

    found = _command()
    if found is None:
        raise Aria2Missing(
            f"aria2c is not installed, and no supported package manager was found "
            f"({', '.join(n for n, _ in MANAGERS)}).\n"
            f"aria2 publishes no official prebuilt binary for macOS or Linux, and this tool will "
            f"not fetch an unofficial one -- it exists to verify downloads, so trusting a "
            f"stranger's binary to do the verifying would defeat the point.\n"
            f"Install it yourself with:\n    {_manual_hint()}"
        )

    name, cmd = found
    log.info("aria2c not found; installing with %s", name)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        raise Aria2Missing(f"`{' '.join(cmd)}` could not be run: {e}") from e

    if proc.returncode != 0:
        raise Aria2Missing(
            f"`{' '.join(cmd)}` failed (exit {proc.returncode}):\n"
            f"{(proc.stderr or proc.stdout).strip()[:500]}\n"
            f"Install it yourself with:\n    {_manual_hint()}"
        )

    if path := find():
        log.info("installed aria2c at %s", path)
        return path

    raise Aria2Missing(
        f"`{' '.join(cmd)}` reported success but aria2c is still not on PATH. "
        f"Open a new shell, or install it yourself with:\n    {_manual_hint()}"
    )
