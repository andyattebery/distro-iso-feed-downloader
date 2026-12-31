"""The user's own command, run after an archive run that placed something.

It runs once per run, not once per file, and only after `state.json` is written and the lock is
released: whatever it starts can read the new state, and can even run this program again.

It is not repeated. The next run that places something runs it again, and until then its failure is
in the log and in the exit code.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
from collections.abc import Sequence

log = logging.getLogger(__name__)

# Between SIGTERM and SIGKILL, once a stop has reached us. Docker's own grace period is as long.
GRACE = 10.0


def run(argv: Sequence[str], placed: Sequence[str], stop: threading.Event) -> bool:
    """Run the hook and wait for it. False if it could not be started, or if it failed.

    A hook that a stop has ended did not fail: it was interrupted, like a download.
    """
    log.info("running the hook %s", argv[0])
    env = {**os.environ, "DISTRO_ISO_PLACED": " ".join(placed)}
    try:
        proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL)
    except OSError as e:
        log.error("the hook could not be started: %s", e)
        return False

    while proc.poll() is None:
        # Not proc.wait(): a stop would then have to wait for the hook.
        if stop.wait(0.1):
            _terminate(proc)
            return True

    if proc.returncode != 0:
        log.error("the hook %s failed with exit code %d", argv[0], proc.returncode)
        return False
    return True


def _terminate(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=GRACE)
    except subprocess.TimeoutExpired:
        log.warning("the hook did not stop; killing it")
        proc.kill()
        proc.wait()
