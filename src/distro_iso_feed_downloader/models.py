"""The feed entry, and the two identifiers derived from it.

`Entry` is a straight projection of one `latest.json` release record. It is deliberately
dumb -- it holds what the feed said and answers questions about itself. Every policy
decision lives elsewhere.

Three things here are load-bearing and each exists because a specific distro broke the
obvious implementation:

**Capability flags, never null-checks.** `download_url` is null for four entries
(`kali:live`, `kali:live-everything`, `kali:installer-everything`, `anduinos:en-us`), so
"is there an HTTP source?" is a question you ask, not a guard you trip over. Both flags
can be true at once (14 entries), so routing is a choice between capabilities, not a
fallthrough.

**The checksum algorithm is not sha256.** It is sha256 on 88 entries, sha512 on 10
(Debian, EndeavourOS), md5 on 4 (Batocera, Bluestar, q4os x2), and *null* on 2 (Tails,
AnduinOS). A hardcoded `checksum=sha-256=` silently corrupts the Debian entries and
outright breaks the md5 ones, so the algorithm is mapped, and a missing checksum omits
the line entirely rather than emitting an empty digest (which aria2 rejects as a parse
error).

**`.part` names carry a version token.** The obvious `.{filename}.part` is *wrong*, and
wrong in the worst way: silently. 25 of 104 entries do not have their version in their
filename, and ~12 of those keep a genuinely constant name across every release --
`openSUSE-Tumbleweed-DVD-x86_64-Current.iso` is byte-identical in name for
`Snapshot20260709` and `Snapshot20260716`, as are Bazzite, NixOS `latest-*`, KDE neon
`*-current`, Aurora and Bluefin. A variant-keyed `.part` would let aria2 `--continue`
append new bytes onto a stale partial and only get caught by the checksum, after wasting
the whole download. Keying the temp file to the *artifact* makes resume correct by
construction.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, fields
from enum import StrEnum

# The feed's compatibility generation. It bumps ONLY on a breaking change (a field removed,
# renamed, or re-meaninged); additions never bump it, and unknown keys are filtered on load.
# So this is an equality pin -- see feed.py.
FEED_SCHEMA = 1

# Every key the feed emits on a release record. Absent values are explicit nulls, never
# omitted, so a missing key means the feed's shape changed under us and we must not guess.
FEED_KEYS = frozenset(
    {
        "version",
        "title",
        "filename",
        "arch",
        "content_type",
        "verify",
        "published",
        "download_url",
        "size",
        "checksum",
        "checksum_algo",
        "signature_url",
        "signing_key_url",
        "signing_key_fingerprint",
        "signature_target",
        "torrent_url",
        "torrent_size",
        "torrent_checksum",
        "torrent_checksum_algo",
        "info_hash",
        "magnet_uri",
    }
)

# The feed's algorithm names -> aria2's. aria2 1.37 reports its own support as
# `Hash Algorithms: sha-1, sha-224, sha-256, sha-384, sha-512, md5, adler32`, so every
# algorithm the feed actually uses is available -- but only under these spellings.
ARIA2_ALGO = {"sha256": "sha-256", "sha512": "sha-512", "sha1": "sha-1", "md5": "md5"}


class Transport(StrEnum):
    HTTP = "http"
    TORRENT = "torrent"


class SignatureTarget(StrEnum):
    """What the detached signature actually covers.

    The feed tells us; we never infer. Inferring from the URL suffix looks easy and is a
    trap -- openSUSE's `...-Current.iso.sha256.asc` reads like a signature over the image
    and is in fact over a checksum file.
    """

    CHECKSUMS = "checksums"
    IMAGE = "image"


@dataclass(frozen=True, slots=True)
class Entry:
    """One release from the feed, plus the `distro:variant` key it was filed under."""

    key: str

    version: str
    title: str
    filename: str
    arch: str
    content_type: str
    verify: str
    published: str

    download_url: str | None = None
    size: int | None = None
    checksum: str | None = None
    checksum_algo: str | None = None
    signature_url: str | None = None
    signing_key_url: str | None = None
    signing_key_fingerprint: str | None = None
    signature_target: str | None = None
    torrent_url: str | None = None
    torrent_size: int | None = None
    torrent_checksum: str | None = None
    torrent_checksum_algo: str | None = None
    info_hash: str | None = None
    magnet_uri: str | None = None

    @classmethod
    def from_json(cls, key: str, record: dict) -> Entry:
        """Build from a `latest.json` record, ignoring keys we don't know.

        Dropping unknown keys is what makes the feed's additions-only contract work: a new
        field appears, older clients keep parsing. Missing *known* keys are a different
        matter and are caught by feed.py's structural check, not silently defaulted here.
        """
        known = {f.name for f in fields(cls)} - {"key"}
        return cls(key=key, **{k: v for k, v in record.items() if k in known})

    def to_json(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self) if f.name != "key"}

    # -- identity -------------------------------------------------------------------

    @property
    def distro(self) -> str:
        return self.key.split(":", 1)[0]

    @property
    def variant(self) -> str:
        return self.key.split(":", 1)[1]

    def guid(self) -> str:
        """`distro:variant:version` -- the feed's identity for *this* artifact.

        Not published in `latest.json` (only in the RSS, which requires a `<guid>` element),
        so we construct it. It moves when the bytes move, which is what makes it the right
        thing to key a `.part` and a state record on.
        """
        return f"{self.key}:{self.version}"

    # -- capabilities ---------------------------------------------------------------

    @property
    def has_http(self) -> bool:
        return self.download_url is not None

    @property
    def has_torrent(self) -> bool:
        return bool(self.torrent_url or self.magnet_uri or self.info_hash)

    # -- naming ---------------------------------------------------------------------

    def part_token(self) -> str:
        """A short digest that changes whenever the artifact does.

        Keyed on the guid plus the strongest identity the entry carries. It must NOT depend
        on the transport: the http->torrent handoff works precisely because the torrent
        writes into the `.part` the HTTP attempt left behind, and a transport-dependent name
        would silently restart the download from zero. (The `gid` handed to aria2 is the
        opposite -- see aria2.py -- because those genuinely are two different downloads.)
        """
        identity = self.checksum or self.info_hash or self.download_url or ""
        return hashlib.sha1(f"{self.guid()}|{identity}".encode()).hexdigest()[:8]

    def part_name(self) -> str:
        return f".{self.filename}.{self.part_token()}.part"

    def control_name(self) -> str:
        """aria2's control file, which always sits alongside its target as `<target>.aria2`."""
        return self.part_name() + ".aria2"

    # -- integrity ------------------------------------------------------------------

    def aria2_checksum(self) -> str | None:
        """The `checksum=` line for aria2's input file, or None when the feed has no digest.

        None on Tails and AnduinOS. Emitting `checksum=sha-256=` with an empty digest is a
        parse error, not a no-op, so the caller must omit the line rather than blank it.
        """
        if not self.checksum or not self.checksum_algo:
            return None
        algo = ARIA2_ALGO.get(self.checksum_algo)
        if algo is None:
            return None
        return f"{algo}={self.checksum}"

    @property
    def target(self) -> SignatureTarget | None:
        if self.signature_target is None:
            return None
        try:
            return SignatureTarget(self.signature_target)
        except ValueError:
            return None
