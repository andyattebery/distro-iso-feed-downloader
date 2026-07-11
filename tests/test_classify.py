"""The classification table, pinned as data.

Every (code, message) pair below was produced by running aria2 1.37.0 against a local
server that returned that condition. None of it is from the manual, and none of it is
guessed.

This file exists to stop someone "simplifying" classify() into a switch on errorCode. That
looks obviously correct and is obviously wrong: code 22 means 403 AND 410 AND 429 AND 500,
and those need three different answers.
"""

from __future__ import annotations

import pytest

from distro_iso_feed_downloader.supervise import Failure, classify

STATUS = "The response status is not successful. status={}"

# (label, errorCode, errorMessage, expected) -- all measured against aria2 1.37.0.
MEASURED = [
    # The four situations that share errorCode 22. This is the whole reason the message
    # is read before the code.
    ("HTTP 410 gone", "22", STATUS.format(410), Failure.STALE_FEED),
    ("HTTP 403 forbidden", "22", STATUS.format(403), Failure.FORBIDDEN),
    ("HTTP 429 rate-limited", "22", STATUS.format(429), Failure.TRANSPORT_DEATH),
    ("HTTP 500 server error", "22", STATUS.format(500), Failure.TRANSPORT_DEATH),
    # 502/503 come back as 29, but the message still carries the status.
    ("HTTP 502", "29", STATUS.format(502), Failure.TRANSPORT_DEATH),
    ("HTTP 503", "29", STATUS.format(503), Failure.TRANSPORT_DEATH),
    # 404 does NOT share code 22 -- with --max-file-not-found=1 it is code 4.
    ("HTTP 404 (max-file-not-found)", "4", "Reached max-file-not-found count=1", Failure.STALE_FEED),
    ("HTTP 404 (no flag)", "3", "", Failure.STALE_FEED),
    # The integrity event. Never falls back: the other transport cannot fix a bad digest.
    ("checksum mismatch", "32", "", Failure.INTEGRITY),
    # Code 1 is ambiguous and MUST be split on the message.
    ("connection refused", "1", "Failed to establish connection, cause: Connection refused",
     Failure.TRANSPORT_DEATH),
    ("stale .aria2 control file", "1", "piece length must not be 0", Failure.BUG),
    # Plain transport deaths.
    ("DNS failure", "19", "Name resolution for x.invalid failed:Domain name not found",
     Failure.TRANSPORT_DEATH),
    ("connection reset mid-body", "2", "", Failure.TRANSPORT_DEATH),
    ("stalled below min-speed", "5", "", Failure.TRANSPORT_DEATH),
    # Local problems. The other transport hits the same wall, so never fall back.
    ("disk full", "9", "", Failure.LOCAL),
]


@pytest.mark.parametrize(
    ("label", "code", "msg", "expected"),
    MEASURED,
    ids=[m[0] for m in MEASURED],
)
def test_classify(label, code, msg, expected):
    assert classify(code, msg) is expected


def test_error_code_22_alone_is_not_enough_information():
    """The load-bearing assertion. If these ever agree, classify() has been broken."""
    gone = classify("22", STATUS.format(410))
    down = classify("22", STATUS.format(500))
    assert gone is Failure.STALE_FEED
    assert down is Failure.TRANSPORT_DEATH
    assert gone is not down, "code 22 spans a stale feed AND a dead server -- read the message"


def test_a_stale_feed_never_falls_back():
    """410/404 mean the artifact is not where the feed says. The torrent won't help, and
    retrying just makes the staleness slower to notice."""
    for code, msg in (("4", "Reached max-file-not-found count=1"), ("22", STATUS.format(410))):
        assert classify(code, msg) is Failure.STALE_FEED


def test_an_integrity_failure_never_falls_back():
    """A bad digest is not a transport problem. Falling back would download 14 GB the other
    way and fail exactly the same check."""
    assert classify("32", "") is Failure.INTEGRITY


def test_unknown_codes_default_to_transport_death():
    """Fallback is capped at one attempt per job, so an unknown code costs at most one retry
    down the other transport. Defaulting to a hard stop would be worse -- it would strand a
    download over an error we simply haven't seen yet."""
    assert classify("99", "something we have never seen") is Failure.TRANSPORT_DEATH
    assert classify(None, None) is Failure.TRANSPORT_DEATH
