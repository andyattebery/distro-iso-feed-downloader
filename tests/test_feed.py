"""The two guards: the schema pin, and the structural check.

They fail differently on purpose. The pin refuses an *announced* break; the structural
check refuses an *unannounced* one. Neither may be relaxed into "warn and carry on" --
mis-parsing a release record is how you download the wrong bytes and verify them against
the wrong digest.
"""

from __future__ import annotations

import json

import pytest

from conftest import feed_with, minimal_record
from distro_iso_feed_downloader.feed import FeedError, parse


def test_parses_the_real_feed(feed_raw):
    entries = parse(feed_raw)
    assert len(entries) == 104


def test_wrong_schema_is_refused(feed_raw):
    """A bump means a field changed meaning. Parsing anyway would mis-read every record."""
    doc = json.loads(feed_raw)
    doc["schema"] = 2
    with pytest.raises(FeedError, match="schema is 2"):
        parse(json.dumps(doc))


def test_missing_schema_is_refused():
    doc = {"releases": {"a:b": minimal_record()}}
    with pytest.raises(FeedError, match="schema is None"):
        parse(json.dumps(doc))


def test_unknown_extra_key_still_parses():
    """Additions must never break us -- that is the whole point of the schema contract.

    If this test ever fails, the client has become the reason the feed cannot add a field.
    """
    raw = feed_with(**{"example:iso": minimal_record(brand_new_field="whatever")})
    entries = parse(raw)
    assert entries["example:iso"].version == "1.0"
    assert not hasattr(entries["example:iso"], "brand_new_field")


@pytest.mark.parametrize("dropped", ["version", "filename", "download_url", "signature_target"])
def test_missing_known_key_is_refused(dropped):
    """The feed emits explicit nulls, never omissions. A missing key means the shape moved.

    Note `download_url` and `signature_target`: both are *null* on many entries, and null is
    fine. Absent is not. Defaulting an absent key to None would paper over exactly the
    reshape this check exists to catch.
    """
    record = minimal_record()
    del record[dropped]
    with pytest.raises(FeedError, match=f"missing \\['{dropped}'\\]"):
        parse(feed_with(**{"example:iso": record}))


def test_malformed_json_is_refused():
    with pytest.raises(FeedError, match="not valid JSON"):
        parse("{oh no")


def test_missing_releases_is_refused():
    with pytest.raises(FeedError, match="no `releases`"):
        parse(json.dumps({"schema": 1}))
