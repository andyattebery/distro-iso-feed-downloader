"""Checking that aria2c can actually do what the plan needs, before the plan starts.

The point is to fail at second 0 with a clear sentence, instead of at minute 40 with an
aria2 usage error nobody can place.

Three things get checked, and the third is the one people forget:

* **A version floor.** The flags this program relies on are old, so the floor is low.
* **BitTorrent**, but only if the plan actually has a torrent job. Failing an HTTP-only run
  because aria2 was built without BT would be gratuitous.
* **The hash algorithms.** `aria2c -v` prints what it supports, and the feed is *not* all
  sha256: it uses sha512 on 10 entries and **md5 on 4** (Batocera, Bluestar, q4os x2). An
  aria2 built without md5 would take the job and fail it mid-run.

Note what is NOT checked: aria2's "GPG support". aria2's only GPG feature is Metalink
signature verification, which this program never uses. Our GPG is `gpg`/`gpgv` on PATH,
checked separately -- and its absence is a warning, not a failure, because GPG is
best-effort on top of the checksum.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess

from .aria2 import ARIA2_MIN_VERSION
from .models import ARIA2_ALGO, Entry, Transport
from .plan import Job

log = logging.getLogger(__name__)

_VERSION_RE = re.compile(r"aria2 version (\d+)\.(\d+)\.(\d+)")


class PreflightError(Exception):
    """aria2c cannot do what this run needs."""


def probe(aria2c: str) -> tuple[tuple[int, int, int], set[str], set[str]]:
    """(version, enabled features, hash algorithms) as reported by `aria2c -v`."""
    try:
        out = subprocess.run(
            [aria2c, "-v"], capture_output=True, text=True, timeout=30, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError) as e:
        raise PreflightError(f"cannot run `{aria2c} -v`: {e}") from e

    m = _VERSION_RE.search(out)
    if not m:
        raise PreflightError(f"cannot parse the version from `{aria2c} -v`")
    version = (int(m[1]), int(m[2]), int(m[3]))

    def listing(label: str) -> set[str]:
        found = re.search(rf"^{label}:(.*)$", out, re.M)
        return {p.strip() for p in found[1].split(",")} if found else set()

    return version, listing("Enabled Features"), listing("Hash Algorithms")


def check(aria2c: str, jobs: list[Job]) -> None:
    version, features, algos = probe(aria2c)

    if version < ARIA2_MIN_VERSION:
        raise PreflightError(
            f"aria2c {'.'.join(map(str, version))} is too old; "
            f"need >= {'.'.join(map(str, ARIA2_MIN_VERSION))}"
        )

    if any(j.transport is Transport.TORRENT for j in jobs) and "BitTorrent" not in features:
        raise PreflightError(
            "this run needs BitTorrent, but aria2c was built without it "
            f"(Enabled Features: {', '.join(sorted(features))})"
        )

    needed = {
        ARIA2_ALGO[j.entry.checksum_algo]
        for j in jobs
        if j.entry.checksum_algo in ARIA2_ALGO and j.entry.checksum
    }
    if missing := needed - algos:
        raise PreflightError(
            f"aria2c does not support {sorted(missing)}, which this run needs "
            f"(it supports: {', '.join(sorted(algos))}). The feed is not all sha256 -- it "
            f"uses sha512 and md5 too."
        )

    if not shutil.which("gpg") or not shutil.which("gpgv"):
        # A warning, not an error: GPG is best-effort on top of the checksum. It becomes
        # fatal only for an entry with no checksum at all, and require_verification catches
        # that at placement time with a much more specific message.
        log.warning(
            "gpg/gpgv not on PATH; signatures cannot be checked. Checksums still are."
        )


def algorithms_needed(entries: list[Entry]) -> set[str]:
    return {
        ARIA2_ALGO[e.checksum_algo] for e in entries if e.checksum and e.checksum_algo in ARIA2_ALGO
    }
