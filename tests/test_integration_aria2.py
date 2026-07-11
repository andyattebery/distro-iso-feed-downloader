"""The aria2 contract, verified against the real binary.

Everything in supervise.py and aria2.py is a claim about how aria2 1.37 behaves. These
tests are what make those claims true rather than remembered.

The local server **must implement Range**. Python's SimpleHTTPRequestHandler does not, and
using it silently turns the resume test into a false failure (errorCode 8, "resume not
supported") that looks like a bug in our code. That cost an hour once; it is why this
server is hand-rolled.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.server
import os
import shutil
import socket
import threading
from pathlib import Path

import pytest

from distro_iso_feed_downloader.aria2 import gid, http_wave
from distro_iso_feed_downloader.config import BUILTIN, Settings
from distro_iso_feed_downloader.models import Entry, Transport
from distro_iso_feed_downloader.plan import Job
from distro_iso_feed_downloader.supervise import Failure, classify, run_wave

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("aria2c") is None, reason="needs a real aria2c"),
]

SIZE = 2 * 1024 * 1024


class RangeHandler(http.server.BaseHTTPRequestHandler):
    """A server that honours Range. SimpleHTTPRequestHandler does NOT -- see module docstring."""

    protocol_version = "HTTP/1.1"
    root: Path

    def log_message(self, *a):
        pass

    def do_GET(self):
        name = self.path.lstrip("/").split("?")[0]
        if name.isdigit():  # /500 -> return that status, for the classify() cases
            self.send_response(int(name))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        path = self.root / name
        if not path.is_file():
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        data = path.read_bytes()
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            lo = int(rng.split("=", 1)[1].split("-")[0] or 0)
            body, status = data[lo:], 206
            self.send_response(status)
            self.send_header("Content-Range", f"bytes {lo}-{len(data) - 1}/{len(data)}")
        else:
            body, status = data, 200
            self.send_response(status)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    root = tmp_path_factory.mktemp("srv")
    data = os.urandom(SIZE)
    (root / "test.iso").write_bytes(data)

    handler = type("H", (RangeHandler,), {"root": root})
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}", data, hashlib.sha256(data).hexdigest()
    httpd.shutdown()


def make_job(url: str, checksum: str | None, out: Path, algo: str = "sha256") -> Job:
    entry = Entry(
        key="example:iso",
        version="1.0",
        title="Example",
        filename="test.iso",
        arch="x86_64",
        content_type="application/x-iso9660-image",
        verify="checksum",
        published="2026-01-01T00:00:00+00:00",
        download_url=url,
        checksum=checksum,
        checksum_algo=algo if checksum else None,
    )
    return Job(
        entry=entry,
        settings=Settings(**{**BUILTIN, "max_retries": 1, "retry_wait": 1, "connect_timeout": 5}),
        transport=Transport.HTTP,
        output_dir=out,
        archive=False,
    )


def test_correct_digest_completes_with_our_exact_part_name(server, tmp_path):
    base, data, digest = server
    job = make_job(f"{base}/test.iso", digest, tmp_path)
    [outcome] = run_wave(http_wave([job], run_dir=tmp_path, output_dir=tmp_path), poll=0.3)

    assert outcome.ok is True
    assert job.part_path.exists(), "aria2 must honour out=<our .part name>"
    assert job.part_path.read_bytes() == data
    # aria2 removes its control file on success.
    assert not job.control_path.exists()


def test_wrong_digest_is_error_code_32(server, tmp_path):
    """The measured value that INTEGRITY classification depends on."""
    base, _, _ = server
    job = make_job(f"{base}/test.iso", "0" * 64, tmp_path)
    [outcome] = run_wave(http_wave([job], run_dir=tmp_path, output_dir=tmp_path), poll=0.3)

    assert outcome.ok is False
    assert outcome.error_code == "32"
    assert outcome.failure is Failure.INTEGRITY
    # The .part is kept for forensics rather than deleted.
    assert job.part_path.exists()


def test_404_is_error_code_4_and_is_not_retried(server, tmp_path):
    """--max-file-not-found=1 turns a 404 into code 4 immediately. Without it, aria2 retries."""
    base, _, digest = server
    job = make_job(f"{base}/missing.iso", digest, tmp_path)
    [outcome] = run_wave(http_wave([job], run_dir=tmp_path, output_dir=tmp_path), poll=0.3)

    assert outcome.ok is False
    assert outcome.error_code == "4"
    assert outcome.failure is Failure.STALE_FEED


@pytest.mark.parametrize(
    ("status", "expected"),
    [(410, Failure.STALE_FEED), (403, Failure.FORBIDDEN), (500, Failure.TRANSPORT_DEATH)],
)
def test_error_code_22_is_disambiguated_by_the_message(server, tmp_path, status, expected):
    """403, 410 and 500 all come back as errorCode 22. Only the message tells them apart."""
    base, _, digest = server
    job = make_job(f"{base}/{status}", digest, tmp_path)
    [outcome] = run_wave(http_wave([job], run_dir=tmp_path, output_dir=tmp_path), poll=0.3)

    assert outcome.ok is False
    assert f"status={status}" in (outcome.error_message or "")
    assert outcome.failure is expected
    assert classify(outcome.error_code, outcome.error_message) is expected


def test_resume_from_a_truncated_part(server, tmp_path):
    """A stall costs seconds, not a 14 GB restart -- provided the server honours Range."""
    base, data, digest = server
    job = make_job(f"{base}/test.iso", digest, tmp_path)
    job.part_path.write_bytes(data[: SIZE // 2])  # a contiguous prefix, no control file

    [outcome] = run_wave(http_wave([job], run_dir=tmp_path, output_dir=tmp_path), poll=0.3)

    assert outcome.ok is True
    assert job.part_path.read_bytes() == data


def test_per_file_completion_fires_as_each_finishes(server, tmp_path):
    """The thing hooks were supposed to give us, without hooks: a file is reported the moment
    it lands, not when the batch ends."""
    base, _, digest = server
    jobs = []
    for i in range(2):
        j = make_job(f"{base}/test.iso", digest, tmp_path)
        # distinct artifacts -> distinct gids and .part names
        j = Job(
            entry=Entry.from_json(f"ex:{i}", {**j.entry.to_json(), "version": f"1.{i}"}),
            settings=j.settings,
            transport=j.transport,
            output_dir=tmp_path,
            archive=False,
        )
        jobs.append(j)

    assert len({gid(j) for j in jobs}) == 2
    seen: list[str] = []
    outcomes = run_wave(
        http_wave(jobs, run_dir=tmp_path, output_dir=tmp_path),
        on_complete=lambda job: seen.append(job.key),
        poll=0.3,
    )
    assert all(o.ok for o in outcomes)
    assert sorted(seen) == ["ex:0", "ex:1"]
