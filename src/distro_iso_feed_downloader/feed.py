"""Fetching and validating `latest.json`.

Two guards, and they catch different things.

**The schema pin** catches an *announced* break. The feed defines `schema` as a
compatibility generation: it bumps only when a field is removed, renamed, or has its
meaning changed, and never for an addition. Its own docs tell consumers to equality-pin,
so we do. A bump means "the fields you depend on are not what you think" -- there is no
safe way to keep going, and guessing would mis-parse rather than fail.

**The structural check** catches an *unannounced* one. A pin alone is worthless against a
feed that quietly reshapes a record while leaving `schema` at 1. Every release must carry
all 21 keys (the feed emits explicit nulls, never omissions), so a missing key means the
shape moved and we stop. Unknown *extra* keys are ignored -- that is exactly what makes
additions non-breaking, and it is why the pin is safe to be strict.

Fetching fails soft. A GitHub outage or a rate-limit must not take the run down and must
never be mistaken for "the feed is empty" -- that way lies wiping an output directory
because raw.githubusercontent.com had a bad minute. `load()` returns None and the caller
no-ops on last-known state.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import httpx

from .models import FEED_KEYS, FEED_SCHEMA, Entry

log = logging.getLogger(__name__)

FEED_URL = "https://raw.githubusercontent.com/andyattebery/distro-iso-feed/main/feed/latest.json"


class FeedError(Exception):
    """The feed parsed, but is not a feed this client can safely read."""


def parse(raw: bytes | str) -> dict[str, Entry]:
    """Validate and parse `latest.json`. Raises FeedError on anything we must not guess at."""
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as e:
        raise FeedError(f"feed is not valid JSON: {e}") from e

    if not isinstance(doc, dict):
        raise FeedError(f"feed must be a JSON object, got {type(doc).__name__}")

    schema = doc.get("schema")
    if schema != FEED_SCHEMA:
        raise FeedError(
            f"feed schema is {schema!r}, this client is built for {FEED_SCHEMA}. "
            f"The feed bumps `schema` only on a breaking change (a field removed, renamed, "
            f"or re-meaninged), so parsing anyway would mis-read the records. Upgrade the "
            f"client."
        )

    releases = doc.get("releases")
    if not isinstance(releases, dict):
        raise FeedError("feed has no `releases` object")

    entries: dict[str, Entry] = {}
    for key, record in releases.items():
        if not isinstance(record, dict):
            raise FeedError(f"{key}: release is not an object")
        if missing := FEED_KEYS - record.keys():
            raise FeedError(
                f"{key}: release is missing {sorted(missing)}. The feed emits every key on "
                f"every record (nulls are explicit), so a missing key means its shape changed "
                f"without a schema bump. Refusing to guess."
            )
        entries[key] = Entry.from_json(key, record)

    return entries


def load(
    source: str = FEED_URL, *, user_agent: str, timeout: float = 30.0
) -> dict[str, Entry] | None:
    """Load the feed from a URL or a local path. None if it could not be fetched.

    None means "could not reach the feed" and the caller must no-op on last-known state.
    It does NOT mean "the feed is empty" -- an unreachable feed is never a reason to touch
    the output directory. A feed that *is* reachable but malformed raises instead, because
    that is a bug we want loudly, not a silent skip.
    """
    if "://" not in source:
        try:
            return parse(Path(source).read_bytes())
        except OSError as e:
            log.error("cannot read feed file %s: %s", source, e)
            return None

    try:
        r = httpx.get(
            source,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": user_agent},
        )
        r.raise_for_status()
    except httpx.HTTPError as e:
        log.error("feed unreachable (%s); leaving last-known state alone", e)
        return None

    return parse(r.content)
