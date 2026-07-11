"""Nail down the exact errorCode for every transport-death trigger.
The entire fallback decision (spec 7) keys off these, so guessing is not acceptable."""
import http.server, socket, subprocess, tempfile, threading
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="aria2codes-")); OUT = ROOT / "out"; OUT.mkdir()


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a): pass

    def do_GET(self):
        code = {"/500": 500, "/503": 503, "/429": 429, "/403": 403, "/410": 410}.get(self.path)
        if code:
            self.send_response(code); self.send_header("Content-Length", "0")
            if code == 429: self.send_header("Retry-After", "1")
            self.end_headers(); return
        if self.path == "/reset":                      # kill the connection mid-body
            self.send_response(200)
            self.send_header("Content-Length", "1000000"); self.end_headers()
            self.wfile.write(b"x" * 100); self.wfile.flush()
            self.connection.close(); return
        self.send_error(404)


PORT = free_port()
httpd = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), H)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
DEAD = free_port()   # nothing listening -> connection refused

CASES = [
    ("connection refused", f"http://127.0.0.1:{DEAD}/x.iso", []),
    ("DNS failure",        "http://no-such-host.invalid/x.iso", []),
    ("HTTP 500",           f"http://127.0.0.1:{PORT}/500", []),
    ("HTTP 503",           f"http://127.0.0.1:{PORT}/503", []),
    ("HTTP 429",           f"http://127.0.0.1:{PORT}/429", []),
    ("HTTP 403",           f"http://127.0.0.1:{PORT}/403", []),
    ("HTTP 410",           f"http://127.0.0.1:{PORT}/410", []),
    ("HTTP 404",           f"http://127.0.0.1:{PORT}/404", ["--max-file-not-found=1"]),
    ("conn reset mid-body", f"http://127.0.0.1:{PORT}/reset", []),
    ("stall (min-speed)",  f"http://127.0.0.1:{PORT}/reset", ["--lowest-speed-limit=1M"]),
]

print(f"{'case':22} {'exit':>4}  meaning")
print("-" * 70)
MEANING = {
    1: "unknown/generic  <-- do NOT auto-fallback on this",
    2: "timeout", 3: "resource not found", 4: "max-file-not-found reached",
    5: "download speed too slow", 6: "network problem", 7: "unfinished downloads",
    8: "resume not supported", 9: "not enough disk space",
    19: "name resolution failed", 22: "bad HTTP header", 24: "HTTP auth failed",
    29: "server overloaded/maintenance", 32: "checksum validation failed",
}
for name, url, extra in CASES:
    inp = ROOT / "in.list"
    inp.write_text(f"{url}\n  out=.probe.part\n")
    for f in OUT.iterdir(): f.unlink()
    p = subprocess.run(
        ["aria2c", "-i", str(inp), f"--dir={OUT}", "--max-tries=1", "--retry-wait=1",
         "--connect-timeout=3", "--timeout=5", "--console-log-level=error",
         "--summary-interval=0", "--file-allocation=none", *extra],
        capture_output=True, text=True, timeout=60)
    rc = p.returncode
    print(f"{name:22} {rc:>4}  {MEANING.get(rc, '???')}")

httpd.shutdown()
