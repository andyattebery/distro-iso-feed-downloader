"""`state.json` -- one current record per variant -- and the `parts.json` sidecar.

Keyed by `distro:variant`, never by guid. Keying by guid would make a new version write a
*new* record instead of replacing the old one, and the file would grow forever while the
question it exists to answer ("what is on disk for this variant right now?") got harder.

**The record's `filename` is the prune lineage authority, and this is the whole reason the
file exists.** The obvious prune -- glob the output dir for files matching the variant --
has no safe pattern: `debian-*` matches `debian:netinst` *and* all nine `debian:live-*`.
There is no filename convention that separates them, so prune does not guess. It deletes
the one filename the previous run recorded, and when there is no record it deletes nothing.

`size_on_disk` + `mtime_ns` make the fast-path skip actually fast. "Skip if the file matches
the feed checksum" as written means re-hashing up to 14 GB on every run, which is not a
skip. Stat first; hash only when the stat disagrees, or on --verify-now.

Writes are atomic (temp file in the same dir, then os.replace). A torn state file is treated
as absent rather than fatal: the reconciler can rebuild what it needs from disk, and a
half-written JSON file is not a reason to refuse to run.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

log = logging.getLogger(__name__)

STATE_SCHEMA = 1


@dataclass(frozen=True, slots=True)
class Record:
    """What we placed for one variant, and what checked it."""

    guid: str
    version: str
    filename: str
    checksum: str | None = None
    checksum_algo: str | None = None
    size_on_disk: int | None = None
    mtime_ns: int | None = None
    transport: str | None = None
    source_url: str | None = None
    verified: dict = field(default_factory=dict)
    placed: str | None = None
    feed_published: str | None = None
    last_seen_size: int | None = None

    @classmethod
    def from_json(cls, d: dict) -> Record:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass(slots=True)
class State:
    variants: dict[str, Record] = field(default_factory=dict)
    last_run: dict = field(default_factory=dict)

    def get(self, key: str) -> Record | None:
        return self.variants.get(key)

    def put(self, key: str, record: Record) -> None:
        self.variants[key] = record


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def load(state_dir: Path) -> State:
    """Load state. A missing or torn file is an empty state, not an error."""
    path = state_dir / "state.json"
    try:
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        return State()
    except (OSError, json.JSONDecodeError) as e:
        log.warning("state.json unreadable (%s); treating as empty and reconciling from disk", e)
        return State()

    if doc.get("schema") != STATE_SCHEMA:
        log.warning(
            "state.json schema is %r, expected %d; treating as empty", doc.get("schema"),
            STATE_SCHEMA,
        )
        return State()

    variants = {
        key: Record.from_json(rec)
        for key, rec in (doc.get("variants") or {}).items()
        if isinstance(rec, dict)
    }
    return State(variants=variants, last_run=doc.get("last_run") or {})


def save(state_dir: Path, state: State, *, output_dir: Path, feed_schema: int) -> None:
    doc = {
        "schema": STATE_SCHEMA,
        "feed_schema": feed_schema,
        "output_dir": str(output_dir),
        "variants": {k: asdict(v) for k, v in sorted(state.variants.items())},
        "last_run": state.last_run,
    }
    _atomic_write(state_dir / "state.json", json.dumps(doc, indent=2, sort_keys=True) + "\n")


# -- the parts sidecar ---------------------------------------------------------------
#
# Maps a `.part` basename -> what it belongs to. This is what lets the reconciler delete a
# superseded partial *positively* rather than by pattern. A `.part` with no sidecar entry is
# left strictly alone: it may be a concurrent one-off's legitimate in-progress resume, and a
# heuristic sweep that "cleans up" someone else's 9 GB download is worse than a stray file.


def load_parts(state_dir: Path) -> dict[str, dict]:
    try:
        doc = json.loads((state_dir / "parts.json").read_text())
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as e:
        log.warning("parts.json unreadable (%s); no partial will be positively identified", e)
        return {}
    return doc if isinstance(doc, dict) else {}


def save_parts(state_dir: Path, parts: dict[str, dict]) -> None:
    _atomic_write(state_dir / "parts.json", json.dumps(parts, indent=2, sort_keys=True) + "\n")
