"""Orchestration: run the waves, verify what lands, place it, prune what it replaced.

**The two waves run concurrently, and that is forced rather than chosen.** aria2's BitTorrent
tuning flags (`--enable-dht`, `--seed-time`, `-j`, `--listen-port`) are process-global -- they
are not in aria2's per-download option list -- so HTTP and torrent downloads cannot share one
invocation. Two processes is the only way. Running them in *sequence* would then reintroduce
exactly the head-of-line blocking the whole design is trying to avoid: one slow torrent at
the end would gate every HTTP file behind it.

**Fallback fires only on transport death, at most once per job.** A 404 or a 410 means the
feed is stale and the torrent will not help. A checksum mismatch is an integrity event and
the other transport will fail the same check after another 14 GB. A disk error hits the same
wall either way. Only "the endpoint is dead" is worth trying the other way, and only once --
the cap is what makes a fallback loop impossible even if a code is ever misread.

**The http->torrent handoff keeps the partial; torrent->http cannot.** BitTorrent fetches
pieces out of order, so a partial torrent is not a contiguous prefix and HTTP `Range` has
nothing to resume from. The asymmetry is real, and pretending otherwise would corrupt a file.
"""

from __future__ import annotations

import logging
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import httpx

from . import aria2, place, reconcile, torrents, verify
from . import state as state_mod
from .config import Config
from .models import Transport
from .plan import Job, Plan
from .state import Record, State
from .supervise import Failure, Outcome, run_wave
from .verify import Verdict

log = logging.getLogger(__name__)

# Only these mean "this endpoint is dead, try the other one".
FALLBACK_ON = {Failure.TRANSPORT_DEATH}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Runner:
    def __init__(
        self,
        cfg: Config | None,
        state: State,
        *,
        output_dir: Path,
        prune: bool,
        stop: threading.Event | None = None,
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.output_dir = output_dir
        self.prune = prune
        self.stop = stop
        self.state_dir = cfg.state_dir if cfg else output_dir / ".state"
        self.failures: list[Outcome] = []
        self.placed: list[str] = []
        # The HTTP and torrent waves run in two threads, and each reports its completions from
        # its own. Verification, placement and pruning are serialised here so that the ordering
        # invariant is what it claims to be -- a single-threaded, readable sequence -- rather
        # than two threads mutating the state map and the output directory at once.
        self._finish_lock = threading.Lock()

    @property
    def _stopping(self) -> bool:
        return self.stop is not None and self.stop.is_set()

    # -- the waves -------------------------------------------------------------------

    def run(self, plan: Plan, run_dir: Path, client: httpx.Client) -> int:
        self.output_dir.mkdir(parents=True, exist_ok=True)

        parts = state_mod.load_parts(self.state_dir)
        reconcile.sweep(self.output_dir, parts, plan.jobs)
        if any(j.archive for j in plan.jobs):
            parts.update(reconcile.record_parts(plan.jobs, _now()))
            state_mod.save_parts(self.state_dir, parts)

        outcomes = self._wave_pass(plan.jobs, run_dir, client)

        # Do not start a fallback wave for a run that is being shut down -- the "failures" it
        # would retry are interrupted downloads, not dead endpoints.
        retries = (
            []
            if self._stopping
            else [o for o in outcomes if not o.ok and self._can_fall_back(o)]
        )
        if retries:
            log.info("%d download(s) failed on transport; trying the other way", len(retries))
            fallback = [self._prepare_fallback(o) for o in retries]
            retried = {o.job.key for o in retries}
            # The first attempt's failure is superseded by the retry, whatever the retry says.
            outcomes = [o for o in outcomes if o.ok or o.job.key not in retried]
            outcomes += self._wave_pass([j for j in fallback if j], run_dir / "fallback", client)

        # ACCUMULATE, never overwrite. `self.failures` already holds the failures raised during
        # verification and placement -- a bad signature, a torrent whose bytes the feed never
        # vouched for, a file nothing checked. Reassigning here would discard every one of them
        # and exit 0 having placed nothing, which is the worst failure this program could have.
        self.failures.extend(o for o in outcomes if not o.ok)
        return len(self.failures)

    def _wave_pass(self, jobs: list[Job], run_dir: Path, client: httpx.Client) -> list[Outcome]:
        run_dir.mkdir(parents=True, exist_ok=True)
        http_jobs = [j for j in jobs if j.transport is Transport.HTTP]
        torrent_jobs = [j for j in jobs if j.transport is Transport.TORRENT]

        waves = []
        if http_jobs:
            waves.append(aria2.http_wave(http_jobs, run_dir=run_dir, output_dir=self.output_dir))
        if torrent_jobs:
            prepared, meta = self._prepare_torrents(torrent_jobs, client)
            if prepared:
                waves.append(
                    aria2.torrent_wave(
                        prepared,
                        run_dir=run_dir,
                        output_dir=self.output_dir,
                        state_dir=self.state_dir,
                        torrents=meta[0],
                        indices=meta[1],
                    )
                )

        if not waves:
            return []

        # Concurrently: a slow torrent must not gate the HTTP files behind it.
        results: list[Outcome] = []
        with ThreadPoolExecutor(max_workers=len(waves)) as pool:
            futures = [
                pool.submit(
                    run_wave,
                    w,
                    on_complete=lambda job: self._finish(job, client),
                    stop=self.stop,
                )
                for w in waves
            ]
            for f in futures:
                results.extend(f.result())
        return results

    def _prepare_torrents(self, jobs: list[Job], client: httpx.Client):
        cache = self.state_dir / "torrents"
        paths: dict[str, Path] = {}
        indices: dict[str, int] = {}
        ok: list[Job] = []
        for job in jobs:
            try:
                path = torrents.fetch(job.entry, client, cache)
                indices[job.key] = torrents.index_for(path, job.entry)
                paths[job.key] = path
                self._guard_partial(job, path)
                ok.append(job)
            except torrents.TorrentError as e:
                log.error("%s: %s", job.key, e)
                self.failures.append(
                    Outcome(job=job, ok=False, failure=Failure.BUG, error_message=str(e))
                )
        return ok, (paths, indices)

    def _guard_partial(self, job: Job, torrent: Path) -> None:
        """Is the `.part` on disk really a prefix of what THIS torrent serves?

        The http->torrent handoff hands the torrent a partial the HTTP attempt left behind.
        Artifact-keying the `.part` proves it holds the right *version*; it does not prove the
        torrent describes the same *bytes*. If the name or the length disagree, discard the
        partial and start clean -- correctness is worth more than the saved bandwidth.
        """
        if not job.part_path.is_file():
            return
        size = job.entry.size or self._known_size(job)
        if torrents.matches_http_artifact(torrent, job.entry, size):
            return
        log.warning(
            "%s: the existing partial does not match what this torrent serves; discarding it",
            job.key,
        )
        job.part_path.unlink(missing_ok=True)
        job.control_path.unlink(missing_ok=True)

    def _known_size(self, job: Job) -> int | None:
        record = self.state.get(job.key)
        return record.last_seen_size if record else None

    # -- fallback ---------------------------------------------------------------------

    def _can_fall_back(self, outcome: Outcome) -> bool:
        if outcome.failure not in FALLBACK_ON:
            return False
        job, e, s = outcome.job, outcome.job.entry, outcome.job.settings
        if job.transport is Transport.HTTP:
            return e.has_torrent and s.torrent
        return e.has_http

    def _prepare_fallback(self, outcome: Outcome) -> Job | None:
        job = outcome.job
        other = Transport.TORRENT if job.transport is Transport.HTTP else Transport.HTTP
        new = job.with_transport(other)

        if other is Transport.TORRENT:
            # Keep the partial: aria2 will hash-check it against the piece hashes and fetch
            # only what is missing. But the HTTP control file MUST go, or the BT download
            # fails outright with "piece length must not be 0".
            job.control_path.unlink(missing_ok=True)
            log.info("%s: http failed; retrying over torrent, reusing the partial", job.key)
        else:
            # BitTorrent writes pieces out of order, so the partial is not a contiguous
            # prefix and HTTP Range cannot resume from it. Discard both and start clean.
            job.part_path.unlink(missing_ok=True)
            job.control_path.unlink(missing_ok=True)
            log.info("%s: torrent failed; retrying over http from scratch", job.key)
        return new

    # -- per-file completion -----------------------------------------------------------

    def _finish(self, job: Job, client: httpx.Client) -> None:
        """Verify, place, prune -- for one file, the moment it lands."""
        with self._finish_lock:
            self._finish_locked(job, client)

    def _finish_locked(self, job: Job, client: httpx.Client) -> None:
        e = job.entry
        part = job.part_path
        if not part.is_file():
            log.error("%s: aria2 reported success but %s is missing", job.key, part.name)
            return

        checks: dict[str, str] = {}

        # aria2 does NOT check the feed's checksum on a torrent. Nobody else does either.
        if job.transport is Transport.TORRENT:
            result = verify.post_hash(e, part)
            if result is False:
                log.error(
                    "%s: the torrent completed and its piece hashes passed, but the bytes do "
                    "not match the checksum the feed published. Not placing it.", job.key
                )
                self.failures.append(
                    Outcome(job=job, ok=False, failure=Failure.INTEGRITY,
                            error_message="torrent post-hash mismatch")
                )
                return
            checks["checksum"] = "pass" if result else "skipped (no checksum in the feed)"
            checks["torrent"] = "pass"
        else:
            checks["checksum"] = "pass" if e.checksum else "none published"

        gpg = verify.GpgResult(Verdict.NOT_APPLICABLE)
        if job.settings.gpg:
            gpg = verify.check_gpg(e, part, client)
            checks["gpg"] = gpg.verdict.value

        if gpg.fatal:
            log.error("%s: signature check failed -- %s. Not placing it.", job.key, gpg.detail)
            self.failures.append(
                Outcome(job=job, ok=False, failure=Failure.INTEGRITY, error_message=gpg.detail)
            )
            return

        if not self._enough(job, gpg, checks):
            return

        if gpg.verdict is Verdict.UNVERIFIED:
            log.warning("%s: %s (placing anyway; the checksum passed)", job.key, gpg.detail)

        st = place.place(part, job.final_path)
        previous = self.state.get(job.key) if job.archive else None
        place.prune(
            self.output_dir,
            previous,
            e.filename,
            enabled=job.archive and self.prune and job.settings.prune,
        )

        if job.archive:
            self.state.put(
                job.key,
                Record(
                    guid=e.guid(),
                    version=e.version,
                    filename=e.filename,
                    checksum=e.checksum,
                    checksum_algo=e.checksum_algo,
                    size_on_disk=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                    transport=job.transport.value,
                    source_url=e.download_url or e.torrent_url,
                    verified={**checks, "detail": gpg.detail},
                    placed=_now(),
                    feed_published=e.published,
                ),
            )
        self.placed.append(job.key)

    def _enough(self, job: Job, gpg: verify.GpgResult, checks: dict) -> bool:
        """Did anything at all actually check this file?

        Worked against the real catalogue, this bites exactly one entry. 102 of 104 have a
        checksum; of the other two, anduinos is torrent-only so its piece hashes are a real
        check. That leaves tails:iso -- HTTP, no checksum, GPG-only -- where a key-server
        blip is the difference between "verified" and "nothing looked at this at all".
        """
        if not job.settings.require_verification:
            return True

        passed = bool(job.entry.checksum) or job.transport is Transport.TORRENT
        if gpg.verdict is Verdict.VERIFIED:
            passed = True

        if not passed:
            log.error(
                "%s: nothing verified this file -- it has no checksum in the feed and the "
                "signature could not be checked (%s). Refusing to place it. Set "
                "`require_verification: false` to override.", job.key, gpg.detail,
            )
            self.failures.append(
                Outcome(job=job, ok=False, failure=Failure.INTEGRITY,
                        error_message="no integrity check passed")
            )
        return passed

    # -- state ------------------------------------------------------------------------

    def save(self, feed_schema: int) -> None:
        if self.cfg is None:
            return
        self.state.last_run = {
            "finished": _now(),
            "placed": sorted(self.placed),
            "failed": sorted({o.job.key for o in self.failures}),
        }
        state_mod.save(
            self.state_dir, self.state, output_dir=self.output_dir, feed_schema=feed_schema
        )


def make_run_dir() -> Path:
    return Path(tempfile.mkdtemp(prefix="distro-iso-run-"))
