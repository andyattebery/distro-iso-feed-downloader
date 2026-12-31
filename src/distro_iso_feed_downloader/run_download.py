"""CLI entry point.

Two orthogonal axes, never three modes -- *selection* is a filter, *archive-semantics* is a
flag, and they compose:

    distro-iso-feed-download              all configured keys, archive ON
    distro-iso-feed-download --archive K  one configured key,  archive ON
    distro-iso-feed-download K            one feed key,        archive OFF (stateless one-off)

The fourth cell (all keys, archive off) has no spelling because it means nothing.

The one-off is deliberately non-destructive. It inherits the resolved *download* settings
but never prunes and never writes state, and it lands in the cwd rather than the archive:
dropping an ad-hoc ISO into the curated set would pollute it, and the next archive run
would prune it back out again, which is a confusing way to lose a file.
"""

from __future__ import annotations

import argparse
import logging
import shutil
import signal
import sys
import threading
import time
from pathlib import Path

import httpx

from . import config as config_mod
from . import hook, install, preflight, runner
from . import plan as plan_mod
from . import state as state_mod
from .config import Config, ConfigError, Settings, defaults_only
from .constants import USER_AGENT
from .feed import FEED_URL, FeedError, load
from .locking import DirLock, LockHeld
from .models import FEED_SCHEMA, Entry

log = logging.getLogger("distro-iso-feed-download")

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_LOCKED = 3
EXIT_PREFLIGHT = 4


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="distro-iso-feed-download",
        description="Keep a directory of current Linux/BSD ISOs, driven by distro-iso-feed.",
    )
    p.add_argument(
        "key",
        nargs="?",
        metavar="DISTRO:VARIANT",
        help="stateless one-off: any feed key. No prune, no state write; output to cwd or -o.",
    )
    p.add_argument(
        "--archive",
        metavar="DISTRO:VARIANT",
        help="force-refresh one key that is already in the config's `select:` list",
    )
    p.add_argument(
        "-c", "--config", default="config/downloader.yaml", type=Path, metavar="FILE"
    )
    p.add_argument(
        "-o", "--output", type=Path, metavar="DIR", help="output dir for the one-off (default: cwd)"
    )
    p.add_argument("--feed", metavar="URL_OR_PATH", help="override the feed source")
    p.add_argument(
        "--dry-run", action="store_true", help="resolve and print the plan; download nothing"
    )
    p.add_argument(
        "--verify-now",
        action="store_true",
        help="rehash on-disk artifacts instead of trusting size+mtime",
    )
    p.add_argument(
        "--interval",
        type=int,
        metavar="SECONDS",
        help="run repeatedly, sleeping SECONDS between runs, for a long-running container. "
        "Without it the program runs once and exits. Archive runs only.",
    )
    p.add_argument("--no-prune", action="store_true", help="archive run without the prune step")
    p.add_argument(
        "--no-install-aria2",
        action="store_true",
        help="fail rather than installing aria2c via the system package manager",
    )
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def _resolve_axes(
    args: argparse.Namespace, entries: dict[str, Entry]
) -> tuple[dict[str, Settings], Path, bool, Config | None]:
    """Collapse the flags into (selection, output_dir, archive, config).

    Everything downstream sees only these. There is no `mode`.
    """
    if args.key and args.archive:
        raise ConfigError("give either a bare KEY (one-off) or --archive KEY, not both")

    # --- the stateless one-off: any feed key, archive OFF, no config required -----------
    if args.key:
        if args.key not in entries:
            raise ConfigError(f"{args.key!r} is not a key in the feed")
        cfg = None
        settings = defaults_only()
        try:
            cfg = config_mod.load(args.config)
            settings = cfg.select.get(args.key, settings)
        except ConfigError:
            # A one-off must work with no config at all -- that is the point of `uvx ... KEY`.
            log.debug("no usable config; using built-in defaults for the one-off")
        output = (args.output or Path.cwd()).expanduser()
        return {args.key: settings}, output, False, cfg

    # --- archive runs: config required -------------------------------------------------
    cfg = config_mod.load(args.config)
    if args.output:
        raise ConfigError("-o/--output applies only to the one-off; archive runs use `output_dir`")

    if args.archive:
        if args.archive not in cfg.select:
            raise ConfigError(
                f"--archive {args.archive}: not in `select:`. An archive refresh acts on the "
                f"maintained set; use a bare `{args.archive}` for a stateless one-off."
            )
        selection = {args.archive: cfg.select[args.archive]}
    else:
        selection = cfg.select

    return selection, cfg.output_dir, True, cfg


def _print_plan(p: plan_mod.Plan) -> None:
    for job in p.jobs:
        e = job.entry
        print(
            f"{e.key:28} {e.version:24} {job.transport.value:8} {e.verify:9} {e.part_name()}"
        )
    for key in p.current:
        print(f"{key:28} {'':24} {'current':8}")
    print(f"\n{p.summary()}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.interval is not None:
        if args.interval < 1:
            log.error("--interval must be at least 1 second")
            return EXIT_USAGE
        if args.key:
            # A one-off has archive semantics OFF: it writes no state, so it has no record of
            # what it placed and the fast-path skip can never fire. Looping it would therefore
            # re-download the same ISO in full, every interval, forever. That is not a thing
            # anyone wants, so say what they probably meant instead of just refusing.
            log.error(
                "--interval applies to archive runs, and %s is a one-off (no state, no prune). "
                "Looping it would re-download the same ISO every interval. To keep %s current, "
                "add it to `select:` in the config and run `--archive %s --interval ...`, or "
                "just `--interval ...` to maintain the whole set.",
                args.key,
                args.key,
                args.key,
            )
            return EXIT_USAGE

    stop = threading.Event()
    _install_signal_handlers(stop)

    # A dry run resolves and prints. Looping that prints the same plan forever and downloads
    # nothing -- in a container it would simply spin. Honour --dry-run and ignore the timer.
    if args.interval is None or args.dry_run:
        if args.dry_run and args.interval is not None:
            log.info("--dry-run: resolving once and exiting, ignoring --interval")
        return _once(args, stop)

    return _loop(args, stop)


def _install_signal_handlers(stop: threading.Event) -> None:
    """Make SIGTERM and SIGINT mean "stop", not "die where you stand".

    Without this, Python's default SIGTERM action terminates the process immediately -- so no
    `finally:` runs, aria2c is never told to stop, and `docker stop` degrades into waiting out
    the 10-second grace period and then SIGKILL. The .part files survive either way (that is
    what the resume machinery is for), but a shutdown that relies on being killed is not a
    shutdown.
    """

    def handler(signum, _frame):
        if stop.is_set():
            # A second Ctrl-C from an impatient human. Honour it.
            log.warning("second signal; exiting immediately")
            raise SystemExit(EXIT_OK)
        log.info(
            "received %s; finishing up (partials are kept and will resume)",
            signal.Signals(signum).name,
        )
        stop.set()

    try:
        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)
    except ValueError:
        # signal.signal() only works on the main thread. Someone calling main() from a worker
        # thread gets no signal handling rather than a crash -- they are not the process, so
        # process signals were never theirs to catch anyway.
        log.debug("not on the main thread; no signal handlers installed")


def _loop(args: argparse.Namespace, stop: threading.Event) -> int:
    """Run forever on a timer. For a long-running container.

    A failed iteration does NOT exit: a dead mirror or a stale feed will very likely be fine in
    an hour, and exiting would turn `restart: unless-stopped` into a hot loop hammering a mirror
    that is merely having a bad day.

    A usage or preflight error DOES exit, because those do not fix themselves. A container that
    restart-loops forever on a typo in the config is a worse failure than one that dies loudly.
    """
    while not stop.is_set():
        started = time.monotonic()
        code = _once(args, stop)

        if code in (EXIT_USAGE, EXIT_PREFLIGHT):
            log.error("exiting: this will not fix itself on a retry (exit %d)", code)
            return code
        if code != EXIT_OK:
            log.warning("run failed (exit %d); retrying at the next interval", code)

        if stop.is_set():
            break

        elapsed = time.monotonic() - started
        delay = max(0.0, args.interval - elapsed)
        log.info("next run in %ds", int(delay))
        # Wait on the event, not sleep(): a stop lands in milliseconds instead of at the end
        # of what may be a 24-hour timer.
        stop.wait(delay)

    log.info("stopped")
    return EXIT_OK


def _once(args: argparse.Namespace, stop: threading.Event) -> int:
    # The feed is loaded before the config is fully resolved because the one-off validates
    # its key against the feed, not against the config.
    try:
        entries = load(args.feed or FEED_URL, user_agent=USER_AGENT)
    except FeedError as e:
        log.error("%s", e)
        return EXIT_USAGE

    if entries is None:
        log.error("feed unreachable; leaving everything as it is")
        return EXIT_FAILED

    try:
        selection, output_dir, archive, cfg = _resolve_axes(args, entries)
    except ConfigError as e:
        log.error("%s", e)
        return EXIT_USAGE

    if args.feed is None and cfg is not None and cfg.feed_url:
        try:
            entries = load(cfg.feed_url, user_agent=USER_AGENT) or entries
        except FeedError as e:
            log.error("%s", e)
            return EXIT_USAGE

    state = state_mod.load(cfg.state_dir) if (archive and cfg) else state_mod.State()

    try:
        plan = plan_mod.build(
            entries,
            selection,
            output_dir=output_dir,
            archive=archive,
            state=state,
            verify_now=args.verify_now,
        )
    except plan_mod.PlanError as e:
        log.error("%s", e)
        return EXIT_USAGE

    if args.dry_run:
        _print_plan(plan)
        return EXIT_OK

    # A one-off writing into the archive directory shares the output dir with archive runs,
    # so it must take the lock -- but it still refuses to prune.
    needs_lock = archive or (cfg is not None and output_dir == cfg.output_dir)
    state_dir = cfg.state_dir if cfg else output_dir / ".state"

    # The lock is taken and released per run, never held across an --interval loop -- otherwise
    # a `docker exec ... --archive debian:netinst` could never get in between iterations.
    try:
        if needs_lock:
            with DirLock(state_dir):
                code, placed = _run(plan, cfg, state, output_dir, args, stop)
        else:
            code, placed = _run(plan, cfg, state, output_dir, args, stop)
    except LockHeld as e:
        log.error("%s", e)
        return EXIT_LOCKED

    # Down here, and not in _run, because the lock has to be free: the hook may well start
    # something that wants it.
    if archive and cfg and cfg.hook and placed and not stop.is_set():
        ok = hook.run(cfg.hook, placed, stop)
        if stop.is_set():
            return EXIT_OK
        if not ok:
            return EXIT_FAILED
    return code


def _run(
    plan: plan_mod.Plan,
    cfg: Config | None,
    state: state_mod.State,
    output_dir: Path,
    args: argparse.Namespace,
    stop: threading.Event,
) -> tuple[int, list[str]]:
    """The exit code, and the names of what was placed."""
    if not plan.jobs:
        log.info("%s", plan.summary())
        return EXIT_OK, []

    try:
        aria2c = install.ensure(allow_install=not args.no_install_aria2)
        preflight.check(aria2c, plan.jobs)
    except (install.Aria2Missing, preflight.PreflightError) as e:
        log.error("%s", e)
        return EXIT_PREFLIGHT, []

    run_dir = runner.make_run_dir()
    r = runner.Runner(cfg, state, output_dir=output_dir, prune=not args.no_prune, stop=stop)

    ua = next(iter(plan.jobs)).settings.user_agent
    try:
        with httpx.Client(headers={"User-Agent": ua}, follow_redirects=True) as client:
            failed = r.run(plan, run_dir, client)
    finally:
        if any(j.archive for j in plan.jobs):
            r.save(FEED_SCHEMA)
        shutil.rmtree(run_dir, ignore_errors=True)

    if stop.is_set():
        # Interrupted, not broken. The pending downloads have no outcome and their .part files
        # are on disk; reporting a failure here would make an orderly shutdown look like a bad
        # run, and in --interval mode would log an alarming error on every clean `docker stop`.
        log.info("placed %d before stopping", len(r.placed))
        return EXIT_OK, r.placed

    log.info("placed %d, failed %d", len(r.placed), len(r.failures))
    return EXIT_FAILED if failed else EXIT_OK, r.placed


if __name__ == "__main__":
    sys.exit(main())
