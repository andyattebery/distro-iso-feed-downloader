"""Fetching the `.torrent` files, and working out what to call their payload.

This has to happen *before* the torrent wave can be built, and that is not an accident of
implementation -- it is forced. `out=` is documented as ignored for BitTorrent, so the only
way to control the output name is `index-out=<INDEX>=<PATH>`, and the index does not exist
until something has parsed the torrent. So we fetch it (they are ~170 KB), parse it, and
only then can we write aria2's input file.

That is also the real reason to prefer a `.torrent` over a magnet -- **not** the reason the
spec gives. The spec says a `.torrent` "carries trackers inline and starts immediately";
Arch's `.torrent` carries **zero** trackers, exactly like its magnet. The actual win is that
the file indices are known up front, which the naming scheme depends on. (A magnet has to
fetch its metadata over BEP-9 first, and aria2 mints a *new* GID for the follow-on content
download when it does, which would break the GID->Job map the supervisor is built on.)

The `info_hash` is cross-checked against the feed. The torrent is fetched over HTTPS from
the distro's own origin, so this is belt-and-braces rather than a trust boundary -- but it
costs one sha1 over 170 KB and it catches a truncated or swapped file before we hand it to
aria2.
"""

from __future__ import annotations

import logging
from pathlib import Path

import httpx

from . import bencode
from .models import Entry

log = logging.getLogger(__name__)


class TorrentError(Exception):
    """The .torrent could not be fetched, parsed, or trusted."""


def fetch(entry: Entry, client: httpx.Client, cache_dir: Path) -> Path:
    """Fetch (or reuse) the `.torrent` for this entry, verifying its info_hash."""
    if not entry.torrent_url:
        raise TorrentError(f"{entry.key}: no torrent_url (magnets are not supported yet)")

    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / f"{entry.key.replace(':', '-')}-{entry.version}.torrent"

    if path.is_file():
        try:
            _validate(path.read_bytes(), entry)
            return path
        except TorrentError:
            log.debug("%s: cached torrent is stale; refetching", entry.key)

    try:
        r = client.get(entry.torrent_url, follow_redirects=True, timeout=60)
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise TorrentError(f"{entry.key}: cannot fetch {entry.torrent_url}: {e}") from e

    _validate(r.content, entry)
    path.write_bytes(r.content)
    return path


def _validate(data: bytes, entry: Entry) -> None:
    try:
        got = bencode.info_hash(data)
    except bencode.BencodeError as e:
        raise TorrentError(f"{entry.key}: not a valid torrent: {e}") from e

    if entry.info_hash and got.lower() != entry.info_hash.lower():
        raise TorrentError(
            f"{entry.key}: the torrent's info_hash is {got}, but the feed says "
            f"{entry.info_hash}. Refusing to use it."
        )


def index_for(path: Path, entry: Entry) -> int:
    try:
        return bencode.payload_index(path.read_bytes(), entry.filename)
    except bencode.BencodeError as e:
        raise TorrentError(f"{entry.key}: {e}") from e


def total_length(path: Path) -> int | None:
    try:
        return bencode.total_length(path.read_bytes())
    except bencode.BencodeError:
        return None


def matches_http_artifact(path: Path, entry: Entry, http_total: int | None) -> bool:
    """Is this torrent serving the same bytes the HTTP attempt was fetching?

    The guard on the http->torrent handoff. Artifact-keying the `.part` proves it holds the
    right *version*; it does not prove the torrent describes the same *bytes*. If the name or
    the length disagree, the partial is discarded and the torrent starts clean -- correctness
    over the saved bandwidth.
    """
    try:
        data = path.read_bytes()
        if bencode.payload_name(data) != entry.filename:
            return False
        if http_total is not None and bencode.total_length(data) != http_total:
            return False
    except bencode.BencodeError:
        return False
    return True
