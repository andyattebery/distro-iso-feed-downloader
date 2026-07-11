"""Building aria2c invocations: the input files, the argv, and the RPC plumbing.

Every flag here was checked against aria2 1.37.0 rather than against the manual's prose.
The ones that are not obvious, and what happens without them:

**`--user-agent`** -- SourceForge hosts 21 of the 104 entries and returns **403** to aria2's
default UA. Without this flag a fifth of the feed hard-fails. See constants.py.

**`--max-file-not-found=1`** -- without it a 404 counts against `--max-tries` and gets
*retried*, which is the opposite of the intent: a 404 on an entry the feed says has an HTTP
source means the feed is stale, and retrying it just makes the staleness slower to notice.

**`--split=1`** -- `--max-connection-per-server=1` alone does NOT stop segmentation, because
`--split` defaults to **5**. Both are needed to keep one connection to a donated mirror.

**`--check-integrity` + `checksum=`** -- aria2 validates the digest itself, before it exits.
But `--checksum` "applies only to HTTP(S)/FTP downloads": on a torrent it does *nothing*,
which is why verify.py hashes torrent output itself.

**`--bt-stop-timeout`** -- the torrent wave's stall-abort. `--lowest-speed-limit`, which the
spec relied on, is documented as having no effect on BitTorrent, and measurement agrees. A
peerless torrent with this set aborts on time; without it, it hangs forever.

**`--enable-dht`** -- not optional. Arch's `.torrent` carries **zero** trackers (so does its
magnet), so DHT is the only way to find a peer for it. Measured: 5 peers in 5 seconds, with
no `--dht-entry-point` needed.

**`--follow-torrent=false`** on the HTTP wave -- a mirror that serves an HTML error page with
a torrent-ish content type must never be allowed to turn into a BitTorrent download.

The RPC secret goes in a 0600 config file, never on argv, because argv is world-readable
in `ps`.

`gid` includes the transport; the `.part` name does not. They look like the same identifier
and have opposite requirements -- see models.part_token().
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import socket
from dataclasses import dataclass
from pathlib import Path

from .models import Transport
from .plan import Job

log = logging.getLogger(__name__)

ARIA2_MIN_VERSION = (1, 36, 0)

# Stop the server offering us a metalink instead of the ISO.
#
# aria2 advertises metalink support in its `Accept` header, and openSUSE's MirrorCache
# CONTENT-NEGOTIATES on it: given aria2's default Accept, the same URL that serves a 262 MB
# ISO to curl returns a **2,261-byte metalink XML document** instead. Because we pass an
# explicit `out=`, aria2 writes that document straight into our `.part` -- and the download
# "succeeds" with an XML file wearing the name of an ISO.
#
# The checksum catches it (errorCode 32), so it fails safe rather than placing rubbish. But it
# breaks all four openSUSE entries, permanently and for no visible reason.
#
# `--follow-metalink=false` does NOT fix this -- measured: aria2 then simply saves the metalink
# rather than following it, which is exactly the broken outcome. The fix is to stop the server
# sending one, by not claiming to understand it.
#
# Following the metalink would be wrong anyway: aria2 mints a NEW GID for the downloads it
# spawns from one, which would break the GID->Job map the supervisor is built on -- the same
# reason magnets have to be materialised first.
ACCEPT_HEADER = "Accept: */*"


def gid(job: Job) -> str:
    """aria2 requires exactly 16 hex characters. 15, 17 and non-hex all throw.

    Includes the transport: an HTTP job and its torrent fallback are two different downloads
    living in two different aria2 processes, and giving them one gid would collide in the
    GID->Job map. (The `.part` name is deliberately the opposite -- the handoff depends on
    both transports writing to the same file.)
    """
    raw = f"{job.key}|{job.entry.version}|{job.transport.value}"
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass(frozen=True, slots=True)
class Wave:
    """One aria2c process: its input file, its config file, and its argv."""

    transport: Transport
    argv: list[str]
    input_file: Path
    conf_file: Path
    port: int
    secret: str
    gids: dict[str, Job]


def http_input(jobs: list[Job]) -> str:
    """aria2's input-file format: a URI, then indented per-download options."""
    lines: list[str] = []
    for job in jobs:
        e = job.entry
        lines.append(e.download_url)
        lines.append(f"  gid={gid(job)}")
        lines.append(f"  out={e.part_name()}")
        # Omit the line entirely when the feed has no digest (tails:iso is the only HTTP
        # entry in this position). `checksum=sha-256=` with an empty digest is a parse
        # error, not a no-op.
        if line := e.aria2_checksum():
            lines.append(f"  checksum={line}")
            lines.append("  check-integrity=true")
    return "\n".join(lines) + "\n"


def torrent_input(jobs: list[Job], torrents: dict[str, Path], indices: dict[str, int]) -> str:
    """One line per local .torrent path, with `index-out` renaming the payload to our `.part`.

    `out=` is documented as ignored for BitTorrent, so the payload is renamed by index --
    which is why we must fetch and parse the .torrent ourselves before we can even build
    this file.
    """
    lines: list[str] = []
    for job in jobs:
        e = job.entry
        lines.append(str(torrents[job.key]))
        lines.append(f"  gid={gid(job)}")
        lines.append(f"  index-out={indices[job.key]}={e.part_name()}")
        lines.append("  check-integrity=true")
    return "\n".join(lines) + "\n"


def _write_conf(path: Path, secret: str) -> None:
    path.write_text(f"rpc-secret={secret}\n")
    path.chmod(0o600)


def _rpc_args(port: int, conf: Path) -> list[str]:
    return [
        f"--conf-path={conf}",
        "--enable-rpc=true",
        "--rpc-listen-all=false",
        f"--rpc-listen-port={port}",
    ]


def http_wave(jobs: list[Job], *, run_dir: Path, output_dir: Path) -> Wave:
    s = jobs[0].settings  # process-global flags come from the first job; see docs/developer.md
    port, secret = free_port(), secrets.token_hex(16)
    inp, conf = run_dir / "http.list", run_dir / "http.conf"
    inp.write_text(http_input(jobs))
    _write_conf(conf, secret)

    argv = [
        "aria2c",
        *_rpc_args(port, conf),
        "-i",
        str(inp),
        f"--dir={output_dir}",
        f"--user-agent={s.user_agent}",
        f"-j{s.max_concurrent_files}",
        f"--max-connection-per-server={s.per_host}",
        f"--split={s.segments}",
        "--continue=true",
        "--auto-file-renaming=false",
        "--check-integrity=true",
        f"--lowest-speed-limit={s.min_speed}",
        f"--max-tries={s.max_retries}",
        f"--retry-wait={s.retry_wait}",
        "--max-file-not-found=1",
        f"--connect-timeout={s.connect_timeout}",
        "--timeout=60",
        "--follow-torrent=false",
        # Do not let the server offer us a metalink. See ACCEPT_HEADER.
        f"--header={ACCEPT_HEADER}",
        "--ftp-pasv=true",
        "--file-allocation=none",
        "--summary-interval=0",
        "--console-log-level=warn",
    ]
    return Wave(
        transport=Transport.HTTP,
        argv=argv,
        input_file=inp,
        conf_file=conf,
        port=port,
        secret=secret,
        gids={gid(j): j for j in jobs},
    )


def torrent_wave(
    jobs: list[Job],
    *,
    run_dir: Path,
    output_dir: Path,
    state_dir: Path,
    torrents: dict[str, Path],
    indices: dict[str, int],
) -> Wave:
    s = jobs[0].settings
    port, secret = free_port(), secrets.token_hex(16)
    inp, conf = run_dir / "torrent.list", run_dir / "torrent.conf"
    inp.write_text(torrent_input(jobs, torrents, indices))
    _write_conf(conf, secret)

    argv = [
        "aria2c",
        *_rpc_args(port, conf),
        "-i",
        str(inp),
        f"--dir={output_dir}",
        f"--user-agent={s.user_agent}",  # BEP-19 web seeds are plain HTTP; same UA rules
        "-j2",
        "--enable-dht=true",
        "--enable-peer-exchange=true",
        "--bt-enable-lpd=true",
        f"--dht-file-path={state_dir / 'dht.dat'}",
        "--seed-time=0",
        "--check-integrity=true",
        f"--bt-stop-timeout={s.stall_seconds}",
        "--follow-torrent=true",
        "--file-allocation=none",
        "--summary-interval=0",
        "--console-log-level=warn",
    ]
    return Wave(
        transport=Transport.TORRENT,
        argv=argv,
        input_file=inp,
        conf_file=conf,
        port=port,
        secret=secret,
        gids={gid(j): j for j in jobs},
    )
