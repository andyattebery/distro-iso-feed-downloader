"""Shared fixtures.

The feed snapshot is vendored rather than fetched. Tests that assert against the real
catalogue (how many entries are torrent-only, which ones carry no checksum) need a fixed
target, and a test that hits the network to find out what it should assert is not a test.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
LATEST = FIXTURES / "latest.json"


@pytest.fixture(scope="session")
def feed_doc() -> dict:
    return json.loads(LATEST.read_text())


@pytest.fixture(scope="session")
def feed_raw() -> str:
    return LATEST.read_text()


def minimal_record(**overrides) -> dict:
    """A record carrying all 21 keys, so a test can omit or corrupt exactly one."""
    record = {
        "version": "1.0",
        "title": "Example 1.0 (x86_64)",
        "filename": "example-1.0-amd64.iso",
        "arch": "x86_64",
        "content_type": "application/x-iso9660-image",
        "verify": "checksum",
        "published": "2026-07-09T23:40:06+00:00",
        "download_url": "https://example.invalid/example-1.0-amd64.iso",
        "size": 1234,
        "checksum": "a" * 64,
        "checksum_algo": "sha256",
        "signature_url": None,
        "signing_key_url": None,
        "signing_key_fingerprint": None,
        "signature_target": None,
        "torrent_url": None,
        "torrent_size": None,
        "torrent_checksum": None,
        "torrent_checksum_algo": None,
        "info_hash": None,
        "magnet_uri": None,
    }
    record.update(overrides)
    return record


def feed_with(**records) -> str:
    return json.dumps({"schema": 1, "releases": records})
