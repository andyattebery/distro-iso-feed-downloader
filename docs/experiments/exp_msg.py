"""Code 22 conflates 403/410/429/500. Does errorMessage disambiguate? The fallback rule needs it."""
import hashlib, http.server, json, secrets, socket, subprocess, threading, time
import tempfile, urllib.request
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="aria2msg-")); OUT = ROOT / "out"; OUT.mkdir()


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a): pass

    def do_GET(self):
        code = int(self.path.strip("/")) if self.path.strip("/").isdigit() else 404
        self.send_response(code); self.send_header("Content-Length", "0")
        if code == 429: self.send_header("Retry-After", "1")
        self.end_headers()


PORT = free_port()
httpd = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), H)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
DEAD = free_port()


def rpc(port, secret, method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": "1", "method": method,
                       "params": [f"token:{secret}", *params]}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/jsonrpc", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.load(r)


def probe(label, url):
    g = hashlib.sha1(label.encode()).hexdigest()[:16]
    inp = ROOT / "in.list"; inp.write_text(f"{url}\n  gid={g}\n  out=.probe.part\n")
    secret = secrets.token_hex(8); rport = free_port()
    conf = ROOT / "c.conf"; conf.write_text(f"rpc-secret={secret}\n"); conf.chmod(0o600)
    p = subprocess.Popen(
        ["aria2c", f"--conf-path={conf}", "-i", str(inp), f"--dir={OUT}",
         "--enable-rpc=true", "--rpc-listen-all=false", f"--rpc-listen-port={rport}",
         "--max-tries=1", "--connect-timeout=3", "--timeout=5", "--max-file-not-found=1",
         "--console-log-level=error", "--summary-interval=0", "--file-allocation=none"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    st, deadline = {}, time.time() + 25
    time.sleep(0.8)
    while time.time() < deadline:
        try:
            st = rpc(rport, secret, "aria2.tellStatus",
                     [g, ["status", "errorCode", "errorMessage"]])["result"]
            if st["status"] in ("complete", "error", "removed"): break
        except Exception:
            pass
        time.sleep(0.3)
    try: rpc(rport, secret, "aria2.shutdown", [])
    except Exception: pass
    try: p.communicate(timeout=8)
    except subprocess.TimeoutExpired: p.kill()
    return st


print(f"{'case':22} {'code':>4}  errorMessage")
print("-" * 92)
for label, url in [
    ("HTTP 403", f"http://127.0.0.1:{PORT}/403"),
    ("HTTP 404", f"http://127.0.0.1:{PORT}/404"),
    ("HTTP 410", f"http://127.0.0.1:{PORT}/410"),
    ("HTTP 429", f"http://127.0.0.1:{PORT}/429"),
    ("HTTP 500", f"http://127.0.0.1:{PORT}/500"),
    ("HTTP 502", f"http://127.0.0.1:{PORT}/502"),
    ("HTTP 503", f"http://127.0.0.1:{PORT}/503"),
    ("connection refused", f"http://127.0.0.1:{DEAD}/x.iso"),
    ("DNS failure", "http://no-such-host.invalid/x.iso"),
]:
    st = probe(label, url)
    print(f"{label:22} {st.get('errorCode','?'):>4}  {st.get('errorMessage','')!r}")

httpd.shutdown()
