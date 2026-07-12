"""Driving an aria2c process and finding out, per download, what actually happened.

**Why RPC and not `--on-download-complete`.** The spec called for aria2's hooks. They cannot
work. aria2 hands a hook exactly three arguments -- GID, file count, path -- and *nothing
about the error*. Its exit status is documented as "based on the last error encountered",
so it cannot attribute a failure to a download either. The fallback rules require telling a
404 (stale feed: do not retry, do not fall back) from a 500 (transport death: fall back)
from a checksum mismatch (integrity: hard stop, never fall back). None of that is knowable
from a hook. So we run aria2 with `--enable-rpc`, give every download a deterministic gid,
and poll `aria2.tellStatus`, which returns the `errorCode` *and* the `errorMessage`.

**Why classify() reads the message before the code.** This is the part that looks like
over-engineering and isn't. Measured against aria2 1.37.0:

    HTTP 403 -> errorCode 22
    HTTP 410 -> errorCode 22
    HTTP 429 -> errorCode 22
    HTTP 500 -> errorCode 22

One code, four situations, and they need three different responses -- a 410 is a stale feed
(do not fall back), a 500 is transport death (do fall back), a 403 is a wall. Switching on
`errorCode` alone would fall back on a 410, which is precisely what the spec forbids. The
`errorMessage` carries `"The response status is not successful. status=NNN"`, so the status
is what we classify on, and the code is only the fallback.

Code 1 is likewise ambiguous: it is *both* "connection refused" (transport death, fall back)
and "piece length must not be 0" (our own bug -- a stale control file left on a handoff).
The message separates them.
"""

from __future__ import annotations

import contextlib
import logging
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from enum import StrEnum

from .aria2 import Wave
from .plan import Job
from .rpc import Rpc, RpcError

log = logging.getLogger(__name__)

_STATUS_RE = re.compile(r"status=(\d{3})")

POLL_SECONDS = 2.0
SHUTDOWN_GRACE = 10.0


class Failure(StrEnum):
    STALE_FEED = "stale_feed"
    FORBIDDEN = "forbidden"
    TRANSPORT_DEATH = "transport_death"
    INTEGRITY = "integrity"
    LOCAL = "local"
    BUG = "bug"


# Terminal, and not worth another transport: the artifact is not where the feed says it is.
STALE_STATUSES = {404, 410}
# Terminal, and the other transport will hit the same wall.
LOCAL_CODES = {9, 16, 17, 18}


def classify(error_code: str | int | None, error_message: str | None) -> Failure:
    """What kind of failure was this? Message first, code second. See the module docstring."""
    msg = error_message or ""
    code = int(error_code) if str(error_code or "").isdigit() else 0

    # An HTTP status in the message beats the code, because code 22 spans 403/410/429/500.
    if m := _STATUS_RE.search(msg):
        status = int(m[1])
        if status in STALE_STATUSES:
            return Failure.STALE_FEED
        if status == 403:
            return Failure.FORBIDDEN
        return Failure.TRANSPORT_DEATH  # 429, 5xx: the server is unwell, try the other way

    if code == 32:
        return Failure.INTEGRITY  # checksum validation failed
    if code in (3, 4):
        return Failure.STALE_FEED  # 3 = not found; 4 = max-file-not-found reached
    if code in LOCAL_CODES:
        return Failure.LOCAL
    if code == 1 and "piece length" in msg:
        # aria2 was handed a .part with a stale HTTP control file next to it. We always
        # delete it on handoff, so this means WE have a bug, not that the network does.
        return Failure.BUG
    if code in (10, 12, 13):
        return Failure.BUG  # control file / already in progress / already existed

    # Everything else -- 1 (connection refused), 2 (timeout), 5 (too slow), 6 (network),
    # 19 (DNS), 29 (overloaded) -- is the endpoint failing us.
    return Failure.TRANSPORT_DEATH


@dataclass(frozen=True, slots=True)
class Outcome:
    job: Job
    ok: bool
    failure: Failure | None = None
    error_code: str | None = None
    error_message: str | None = None

    def hint(self) -> str | None:
        """A human hint for failures whose cause is not what the error says it is."""
        if self.failure is Failure.FORBIDDEN and "sourceforge" in (
            self.job.entry.download_url or ""
        ):
            return (
                "403 from sourceforge.net -- this is almost always a User-Agent rejection, "
                "not a permissions problem. Check `user_agent` in the config; aria2's default "
                "UA is blocked outright."
            )
        if self.failure is Failure.BUG:
            return "this is a bug in the downloader, not in the network or the mirror"
        return None


def _terminate(proc: subprocess.Popen) -> None:
    """aria2 has no --stop-with-process, so an orphaned aria2c is a real failure mode.

    This signals the aria2c *process*, not its process group -- `start_new_session=True` makes
    it a group leader, but nothing here calls `killpg`. That is fine because aria2c spawns no
    children of its own. If it ever did, they would orphan, and this would need to become a
    `os.killpg(os.getpgid(proc.pid), ...)`.
    """
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=SHUTDOWN_GRACE)
    except subprocess.TimeoutExpired:
        log.warning("aria2c did not exit; killing")
        try:
            proc.kill()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
    except OSError:
        pass


def run_wave(
    wave: Wave,
    *,
    on_complete=None,
    poll: float = POLL_SECONDS,
    stop: threading.Event | None = None,
) -> list[Outcome]:
    """Run one aria2c process to completion, reporting each download as it finishes.

    `on_complete(job)` fires the moment *that file* is done -- not at batch end. That is what
    the spec wanted from hooks, and we get it without them: a slow torrent cannot hold up the
    verification and placement of a file that finished ten minutes ago.

    `stop` is how `docker stop` (and Ctrl-C, and systemd) actually work. Without it, a SIGTERM
    arriving mid-download would leave this loop polling until the download finished -- which
    for a 14 GB ISO is hours -- and Docker would give up after its 10-second grace and SIGKILL
    us. The `.part` would survive and the next run would resume, so nothing is *lost*, but it
    is not a shutdown; it is a hang followed by an execution. Checking the event here turns it
    into a shutdown: tell aria2c to stop, let the `finally:` reap it, and leave the partials
    for the next run to pick up.
    """
    proc = subprocess.Popen(
        wave.argv,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    rpc = Rpc(wave.port, wave.secret)
    outcomes: dict[str, Outcome] = {}
    pending = dict(wave.gids)

    try:
        time.sleep(1.0)  # let the RPC server bind
        while pending:
            if stop is not None and stop.is_set():
                log.info("stop requested; shutting aria2c down (partials are kept and resume)")
                break

            if proc.poll() is not None and not _drain(rpc, pending, outcomes, on_complete):
                # aria2 exited and we cannot ask it anything more. Anything still pending
                # never reported: treat it as transport death rather than inventing success.
                for gid, job in pending.items():
                    outcomes[gid] = Outcome(
                        job=job,
                        ok=False,
                        failure=Failure.TRANSPORT_DEATH,
                        error_message="aria2c exited without reporting this download",
                    )
                pending.clear()
                break

            _drain(rpc, pending, outcomes, on_complete)
            # Wait on the event rather than sleeping, so a stop lands within milliseconds
            # instead of at the end of the poll interval.
            if pending:
                if stop is not None:
                    if stop.wait(poll):
                        continue  # re-check at the top, which breaks
                else:
                    time.sleep(poll)

        with contextlib.suppress(RpcError):
            rpc.shutdown()
    finally:
        _terminate(proc)
        rpc.close()

    # Note what is deliberately absent: when interrupted, the still-pending downloads get NO
    # outcome at all. They are neither successes nor failures -- they were interrupted, and
    # their .part files are on disk waiting to resume. Recording them as failures would make an
    # orderly shutdown look like a broken run, and would trip the transport-fallback logic into
    # retrying a download that was never actually failing.
    return [outcomes[g] for g in wave.gids if g in outcomes]


def _drain(rpc: Rpc, pending: dict[str, Job], outcomes: dict[str, Outcome], on_complete) -> bool:
    """Poll every outstanding gid once. Returns False if the RPC server is gone."""
    reachable = False
    for gid in list(pending):
        try:
            st = rpc.tell_status(gid)
        except RpcError:
            continue
        reachable = True
        status = st.get("status")
        if status not in ("complete", "error", "removed"):
            continue

        job = pending.pop(gid)
        if status == "complete":
            log.info("%s: downloaded", job.key)
            outcomes[gid] = Outcome(job=job, ok=True)
            if on_complete:
                on_complete(job)
        else:
            code, msg = st.get("errorCode"), st.get("errorMessage")
            failure = classify(code, msg)
            outcome = Outcome(
                job=job, ok=False, failure=failure, error_code=code, error_message=msg
            )
            log.error("%s: %s (aria2 code %s: %s)", job.key, failure.value, code, msg)
            if hint := outcome.hint():
                log.error("%s: %s", job.key, hint)
            outcomes[gid] = outcome
    return reachable


__all__ = ["Failure", "Outcome", "classify", "run_wave"]
