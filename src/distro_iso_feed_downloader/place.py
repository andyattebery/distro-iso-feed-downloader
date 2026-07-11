"""Putting the file where it belongs, and removing the one it replaces -- in that order.

**The ordering invariant.** Per file, strictly:

    1. download            -> .part
    2. aria2 checks the checksum (HTTP), or the piece hashes did (torrent)
    3. our own checks      -> torrent post-hash, GPG
    4. atomic rename       -> .part becomes the final name
    5. ONLY NOW, prune the version it replaced

Prune is last, never first and never concurrent. A crash at any point therefore leaves
either the old file, or both files -- **never neither**. That is the entire property. It is
also why the `.part` must live in the output directory: `os.replace` is only atomic within
a filesystem, so a temp dir on another mount would silently turn step 4 into a copy, and a
crash mid-copy into a truncated ISO wearing a valid name.

**The prune guard.** `prune` deletes the filename the *previous* run recorded, and nothing
else. Not a glob -- there is no safe pattern, because `debian-*` matches `debian:netinst`
and all nine `debian:live-*` alike, and no naming convention separates them.

And it does nothing at all when the old filename equals the new one. That is not a
micro-optimisation, it is a guard against deleting the ISO we just placed: for the ~12
rolling images (openSUSE Tumbleweed `-Current`, Bazzite, NixOS `latest-*`, KDE neon
`-current`, Aurora, Bluefin) the filename never changes between versions. `os.replace` has
already overwritten the old file in place, so "delete the old version's file" would delete
the new one. Prune-last ordering does not save you here. Only the guard does.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from .state import Record

log = logging.getLogger(__name__)


def _fsync_dir(path: Path) -> None:
    """Make the rename itself durable, not just the bytes it points at."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError:
        pass  # some filesystems refuse to fsync a directory; the rename is still atomic
    finally:
        os.close(fd)


def place(part: Path, final: Path) -> os.stat_result:
    """Step 4: make the verified `.part` the real thing, atomically."""
    with part.open("rb") as f:
        os.fsync(f.fileno())
    os.replace(part, final)  # same filesystem by construction -- both are in the output dir
    _fsync_dir(final.parent)
    log.info("placed %s", final.name)
    return final.stat()


def prune(output_dir: Path, previous: Record | None, new_filename: str, *, enabled: bool) -> None:
    """Step 5: remove the version this one replaces. Never anything else."""
    if not enabled or previous is None:
        # No record means we do not know this variant's lineage, and a guess here deletes
        # somebody's ISO. Do nothing.
        return

    old = previous.filename
    if not old or old == new_filename:
        # A rolling image: same name, already overwritten in place by os.replace. Deleting
        # "the old file" here would delete the file we just placed.
        log.debug("nothing to prune for %s (filename unchanged)", new_filename)
        return

    stale = output_dir / old
    if not stale.is_file():
        return

    try:
        stale.unlink()
        log.info("pruned %s (superseded by %s)", old, new_filename)
    except OSError as e:
        log.warning("could not prune %s: %s", stale, e)
