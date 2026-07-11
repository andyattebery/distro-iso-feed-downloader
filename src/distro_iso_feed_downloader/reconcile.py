"""A messy output directory is the normal startup path, not an exception.

After a reboot, a Ctrl-C, or a dropped connection, there will be leftover `.part` files and
their `.aria2` control files. Reconciling them is a *deletion* problem, and deletion is
where a downloader gets to destroy someone's afternoon, so the rule is conservative:

**Delete only what we can positively identify as superseded.** The `parts.json` sidecar says
which artifact each `.part` belongs to. If a partial names an artifact we no longer want --
the version moved, or the key was deselected -- it is dead and gets removed, together with
its control file, as a pair. (Removing one without the other leaves aria2 confused: an
orphaned control file makes it refuse a fresh download, and an orphaned `.part` makes it
resume from a state it has no record of.)

**A `.part` with no sidecar entry is left strictly alone.** It might be a concurrent
one-off's legitimate in-progress resume -- a 9 GB download somebody started ten minutes ago.
Blanket-deleting unknown partials would be a tidy-looking way to destroy that. This is also
why a one-off writes no sidecar: it is `archive=False`, so it writes no state at all, and
its partial is therefore invisible to this sweep by construction.

The cost of that conservatism, stated plainly: an abandoned one-off `.part` inside the
archive directory is never cleaned up automatically. It is a dotfile, it shows up in
--dry-run, and a human can delete it. That is a better failure than the alternative.
"""

from __future__ import annotations

import logging
from pathlib import Path

from .plan import Job

log = logging.getLogger(__name__)


def sweep(
    output_dir: Path,
    parts: dict[str, dict],
    jobs: list[Job],
    *,
    dry_run: bool = False,
) -> tuple[list[str], list[str]]:
    """Remove superseded partials. Returns (deleted, left_alone)."""
    if not output_dir.is_dir():
        return [], []

    wanted = {job.entry.part_name(): job.entry.guid() for job in jobs}
    deleted: list[str] = []
    left: list[str] = []

    for part in sorted(output_dir.glob(".*.part")):
        name = part.name
        record = parts.get(name)

        if record is None:
            # Unknown provenance. Never guess -- see the module docstring.
            log.debug("%s: no sidecar entry; leaving it alone", name)
            left.append(name)
            continue

        if wanted.get(name) == record.get("guid"):
            log.debug("%s: resume target for %s", name, record.get("key"))
            continue

        # Positively superseded or deselected.
        control = part.with_name(name + ".aria2")
        if dry_run:
            deleted.append(name)
            continue
        for victim in (part, control):
            try:
                victim.unlink(missing_ok=True)
            except OSError as e:
                log.warning("could not remove %s: %s", victim, e)
        log.info("removed superseded partial %s (%s)", name, record.get("key", "?"))
        deleted.append(name)

    # An .aria2 whose .part is gone confuses aria2 into refusing the next download.
    for control in sorted(output_dir.glob(".*.part.aria2")):
        if not control.with_name(control.name[: -len(".aria2")]).exists():
            if not dry_run:
                control.unlink(missing_ok=True)
            log.debug("removed orphaned control file %s", control.name)

    return deleted, left


def record_parts(jobs: list[Job], started: str) -> dict[str, dict]:
    """The sidecar for this run's partials. Archive runs only -- a one-off writes no state."""
    return {
        job.entry.part_name(): {
            "key": job.key,
            "guid": job.entry.guid(),
            "transport": job.transport.value,
            "started": started,
        }
        for job in jobs
        if job.archive
    }
