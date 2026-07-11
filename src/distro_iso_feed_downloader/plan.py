"""Turning the feed plus the config into a list of jobs.

Two orthogonal axes, per the spec: *selection* is a filter, *archive-semantics* is a flag.
They compose, so there is one code path and not three modes. `archive=False` means no
prune, no state write, and output wherever the caller said -- it does not mean a different
downloader.

**Transport is chosen from two capability flags, never from a null-check.** `download_url`
is null on four entries, and `has_torrent` is true on eighteen, and both are true on
fourteen. Asking "which transports can serve this?" and then "which do we prefer?" is the
only formulation that handles all three populations without a special case. Writing
`if entry.download_url:` instead would send kali:live down the HTTP path with a URL of
None.

The default preference is HTTP, not torrent, because torrent failure modes (a thin swarm,
no peers, a slow ramp) are unpredictable and should be opted into rather than inflicted.

**The fast-path skip is a stat, not a hash.** "Skip it if the file already matches the feed
checksum" costs a full re-read of up to 14 GB on every run, which is not a fast path at
all. The state record carries the size and mtime we placed; if those still match, the file
is the one we verified. If they don't, we fall back to hashing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from .config import Settings
from .models import Entry, Transport
from .state import Record, State

log = logging.getLogger(__name__)


class PlanError(Exception):
    """The plan cannot be built -- a selected key is unusable as configured."""


@dataclass(frozen=True, slots=True)
class Job:
    entry: Entry
    settings: Settings
    transport: Transport
    output_dir: Path
    archive: bool

    @property
    def key(self) -> str:
        return self.entry.key

    @property
    def part_path(self) -> Path:
        return self.output_dir / self.entry.part_name()

    @property
    def control_path(self) -> Path:
        return self.output_dir / self.entry.control_name()

    @property
    def final_path(self) -> Path:
        return self.output_dir / self.entry.filename

    def with_transport(self, transport: Transport) -> Job:
        """The same artifact, fetched the other way -- i.e. a transport fallback.

        Note the `.part` path is unchanged by construction: the whole point of the
        http->torrent handoff is that the torrent picks up the bytes HTTP already fetched.
        """
        return Job(
            entry=self.entry,
            settings=self.settings,
            transport=transport,
            output_dir=self.output_dir,
            archive=self.archive,
        )


def choose_transport(entry: Entry, settings: Settings) -> Transport:
    """Route by capability, then by preference. Raises if nothing can serve this entry."""
    can_http = entry.has_http
    can_torrent = entry.has_torrent and settings.torrent

    if not can_http and not can_torrent:
        if entry.has_torrent:
            raise PlanError(
                f"{entry.key}: has no HTTP source and `torrent` is disabled, so there is no "
                f"way to fetch it. Enable torrent for this key, or deselect it."
            )
        raise PlanError(f"{entry.key}: the feed offers no download_url and no torrent")

    if can_http and can_torrent:
        return Transport.TORRENT if settings.prefers_torrent else Transport.HTTP
    if can_torrent:
        return Transport.TORRENT
    if settings.prefers_torrent:
        # Preference is a preference, not a demand. A key configured for torrent that has no
        # torrent is served over HTTP rather than failed -- capability wins.
        log.debug("%s: prefers torrent but the feed has none; using http", entry.key)
    return Transport.HTTP


def is_current(entry: Entry, record: Record | None, final: Path, *, verify_now: bool) -> bool:
    """Is the placed file already this exact artifact? A stat, not a hash."""
    if record is None or record.guid != entry.guid():
        return False
    if not final.is_file():
        return False
    if verify_now:
        return False
    st = final.stat()
    if record.size_on_disk is None or record.mtime_ns is None:
        return False
    return st.st_size == record.size_on_disk and st.st_mtime_ns == record.mtime_ns


@dataclass(frozen=True, slots=True)
class Plan:
    jobs: list[Job]
    current: list[str]
    missing: list[str]

    def summary(self) -> str:
        return (
            f"{len(self.jobs)} to download, {len(self.current)} already current, "
            f"{len(self.missing)} not in the feed"
        )


def build(
    entries: dict[str, Entry],
    selection: dict[str, Settings],
    *,
    output_dir: Path,
    archive: bool,
    state: State | None = None,
    verify_now: bool = False,
) -> Plan:
    jobs: list[Job] = []
    current: list[str] = []
    missing: list[str] = []

    for key, settings in sorted(selection.items()):
        entry = entries.get(key)
        if entry is None:
            # Not fatal: the feed can lag a config, and a run that refuses to do anything
            # because one key is unknown is worse than one that does the other 40.
            log.warning("%s: not in the feed; skipping", key)
            missing.append(key)
            continue

        transport = choose_transport(entry, settings)
        final = output_dir / entry.filename
        record = state.get(key) if (state and archive) else None

        if is_current(entry, record, final, verify_now=verify_now):
            log.debug("%s: already current (%s)", key, entry.version)
            current.append(key)
            continue

        jobs.append(
            Job(
                entry=entry,
                settings=settings,
                transport=transport,
                output_dir=output_dir,
                archive=archive,
            )
        )

    return Plan(jobs=jobs, current=current, missing=missing)
