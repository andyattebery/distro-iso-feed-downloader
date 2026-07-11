"""Verify the torrent + http->torrent-handoff claims. These are the plan's most speculative.

Uses a BEP-19 web seed (`url-list`) rather than a peer swarm: same BitTorrent engine,
same piece-hash verification, same index-out code path, but deterministic on loopback
(no tracker, no DHT, no LPD multicast).
"""
import hashlib, http.server, json, os, secrets, socket, subprocess
import tempfile, threading, time, urllib.request
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="aria2bt-")); SRV = ROOT / "srv"; OUT = ROOT / "out"
RUN = ROOT / "run"
for d in (SRV, OUT, RUN): d.mkdir()

SIZE = 8 * 1024 * 1024
PIECE = 256 * 1024
DATA = os.urandom(SIZE)
NAME = "test-2026.1-amd64.iso"
(SRV / NAME).write_bytes(DATA)
SHA256 = hashlib.sha256(DATA).hexdigest()


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class RangeHandler(http.server.BaseHTTPRequestHandler):
    """SimpleHTTPRequestHandler does NOT do Range (exp_http EXP6 proved it). This does."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *a): pass

    def do_HEAD(self): self._serve(head=True)
    def do_GET(self): self._serve(head=False)

    def _serve(self, head):
        p = SRV / self.path.lstrip("/").split("?")[0]
        if not p.is_file():
            self.send_response(404); self.send_header("Content-Length", "0")
            self.end_headers(); return
        data = p.read_bytes()
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            spec = rng.split("=", 1)[1].split(",")[0]
            lo, _, hi = spec.partition("-")
            lo = int(lo) if lo else 0
            hi = int(hi) if hi else len(data) - 1
            body = data[lo:hi + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {lo}-{hi}/{len(data)}")
        else:
            body = data
            self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        if not head:
            try: self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError): pass


HPORT = free_port()
httpd = http.server.ThreadingHTTPServer(("127.0.0.1", HPORT), RangeHandler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{HPORT}"


def benc(o):
    if isinstance(o, int): return b"i" + str(o).encode() + b"e"
    if isinstance(o, bytes): return str(len(o)).encode() + b":" + o
    if isinstance(o, str): return benc(o.encode())
    if isinstance(o, list): return b"l" + b"".join(benc(x) for x in o) + b"e"
    if isinstance(o, dict):
        return b"d" + b"".join(benc(k) + benc(v) for k, v in sorted(o.items())) + b"e"
    raise TypeError(o)


pieces = b"".join(hashlib.sha1(DATA[i:i + PIECE]).digest() for i in range(0, SIZE, PIECE))
info = {b"name": NAME.encode(), b"piece length": PIECE, b"pieces": pieces, b"length": SIZE}
INFO_HASH = hashlib.sha1(benc(info)).hexdigest()
TOR = ROOT / "test.torrent"
TOR.write_bytes(benc({b"info": info, b"url-list": f"{BASE}/".encode()}))  # BEP-19 web seed
print(f"torrent: name={NAME} size={SIZE} piece={PIECE} pieces={len(pieces)//20}")
print(f"infohash={INFO_HASH}  webseed={BASE}/\n")


def rpc(port, secret, method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": "1", "method": method,
                       "params": [f"token:{secret}", *params]}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/jsonrpc", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.load(r)


def leech(name, lines, extra=()):
    d = RUN / name; d.mkdir(exist_ok=True)
    inp = d / "in.list"; inp.write_text("\n".join(lines) + "\n")
    secret = secrets.token_hex(8); port = free_port()
    conf = d / "aria2.conf"; conf.write_text(f"rpc-secret={secret}\n"); conf.chmod(0o600)
    argv = ["aria2c", f"--conf-path={conf}", "-i", str(inp), f"--dir={OUT}",
            "--enable-rpc=true", "--rpc-listen-all=false", f"--rpc-listen-port={port}",
            "--enable-dht=false", "--bt-enable-lpd=false", "--enable-peer-exchange=false",
            "--seed-time=0", "--follow-torrent=true", f"--listen-port={free_port()}",
            "--file-allocation=none", "--console-log-level=error", "--summary-interval=0",
            *extra]
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, start_new_session=True)
    gids = [ln.split("gid=")[1].strip() for ln in lines if "gid=" in ln]
    res, deadline = {}, time.time() + 90
    time.sleep(1.5)
    peak = {}
    while len(res) < len(gids) and time.time() < deadline:
        for g in gids:
            if g in res: continue
            try:
                st = rpc(port, secret, "aria2.tellStatus",
                         [g, ["gid", "status", "errorCode", "errorMessage", "files",
                              "completedLength", "totalLength"]])["result"]
            except Exception:
                continue
            peak[g] = st
            if st["status"] in ("complete", "error", "removed"):
                res[g] = st
        time.sleep(0.3)
    res = res or peak
    try: rpc(port, secret, "aria2.shutdown", [])
    except Exception: pass
    try: out, _ = proc.communicate(timeout=15)
    except subprocess.TimeoutExpired: proc.kill(); out = ""
    return res, proc.returncode, out


PART = f".{NAME}.a1b2c3d4.part"
gid = lambda n: hashlib.sha1(n.encode()).hexdigest()[:16]

print("=" * 78)
print("EXP 7  torrent + index-out=1=<.part name>  ->  does aria2 honor OUR output name?")
g = gid("bt1")
r, rc, out = leech("bt1", [str(TOR), f"  gid={g}", f"  index-out=1={PART}"],
                   extra=["--bt-stop-timeout=60"])
st = r.get(g, {})
print(f"  status={st.get('status')!r} errorCode={st.get('errorCode')!r} exit={rc}")
print(f"  dir listing: {sorted(p.name for p in OUT.iterdir())}")
print(f"  OUR name on disk: {(OUT/PART).exists()}")
if (OUT / PART).exists():
    print(f"  bytes correct: {(OUT/PART).read_bytes() == DATA}")
if out.strip(): print(f"  aria2: {out.strip()[:200]}")

print()
print("=" * 78)
print("EXP 8  HANDOFF: pre-seeded 50% .part (contiguous HTTP prefix), NO .aria2 control file")
print("       claim: aria2 hash-checks the existing pieces and fetches only the missing ones")
for p in OUT.iterdir(): p.unlink()
half = (SIZE // PIECE // 2) * PIECE
(OUT / PART).write_bytes(DATA[:half])
print(f"  pre-seeded {half} of {SIZE} bytes ({half/SIZE:.0%})")
g = gid("bt2")
r, rc, out = leech("bt2", [str(TOR), f"  gid={g}", f"  index-out=1={PART}",
                           "  check-integrity=true"], extra=["--bt-stop-timeout=60"])
st = r.get(g, {})
print(f"  status={st.get('status')!r} errorCode={st.get('errorCode')!r} exit={rc}")
ok = (OUT / PART).exists() and (OUT / PART).read_bytes() == DATA
print(f"  final bytes correct: {ok}")
print(f"  ==> DOUBLE-SPEND RULE (spec 7) IS {'REAL' if ok else 'BROKEN'}")

print()
print("=" * 78)
print("EXP 9  same, but LEAVE a stale HTTP-shaped .aria2 control file behind")
print("       claim: aria2 BT fails ('Piece length differed from control file')")
for p in OUT.iterdir(): p.unlink()
(OUT / PART).write_bytes(DATA[:half])
(OUT / (PART + ".aria2")).write_bytes(bytes.fromhex("0001") + b"\x00" * 30)
g = gid("bt3")
r, rc, out = leech("bt3", [str(TOR), f"  gid={g}", f"  index-out=1={PART}",
                           "  check-integrity=true"], extra=["--bt-stop-timeout=30"])
st = r.get(g, {})
print(f"  status={st.get('status')!r} errorCode={st.get('errorCode')!r} exit={rc}")
print(f"  errorMessage={st.get('errorMessage')!r}")
if out.strip(): print(f"  aria2: {out.strip()[:250]}")
print("  ==> is deleting the .aria2 on handoff MANDATORY?")

print()
print("=" * 78)
print("EXP 10  gid= validation: is exactly 16 hex chars required?")
for label, g in (("15 chars", "a" * 15), ("16 chars", "b" * 16),
                 ("17 chars", "c" * 17), ("16 non-hex", "z" * 16)):
    d = RUN / f"gid-{label.replace(' ','')}"; d.mkdir(exist_ok=True)
    inp = d / "in.list"; inp.write_text(f"{BASE}/{NAME}\n  gid={g}\n  out=.x.part\n")
    p = subprocess.run(["aria2c", "-i", str(inp), f"--dir={OUT}", "--dry-run=true",
                        "--console-log-level=error"], capture_output=True, text=True)
    first = (p.stdout + p.stderr).strip().splitlines()
    print(f"  {label:12} exit={p.returncode:3} {first[0][:80] if first else 'accepted'}")

print()
print("=" * 78)
print("EXP 11  404 WITHOUT --max-file-not-found  ->  is it errorCode 3? (plan assumed 3)")
d = RUN / "404b"; d.mkdir(exist_ok=True)
inp = d / "in.list"; inp.write_text(f"{BASE}/nope.iso\n  out=.nope.part\n")
p = subprocess.run(["aria2c", "-i", str(inp), f"--dir={OUT}", "--max-tries=1",
                    "--console-log-level=error"], capture_output=True, text=True)
print(f"  no --max-file-not-found : exit={p.returncode}")
p = subprocess.run(["aria2c", "-i", str(inp), f"--dir={OUT}", "--max-tries=2",
                    "--max-file-not-found=1", "--retry-wait=1",
                    "--console-log-level=error"], capture_output=True, text=True)
print(f"  --max-file-not-found=1  : exit={p.returncode}")
print("  ==> BOTH 3 and 4 must map to STALE_FEED in the decision table")

print()
print("=" * 78)
print("EXP 12  resume a truncated .part over a RANGE-CAPABLE server (exp_http EXP6 redo)")
for p in OUT.iterdir(): p.unlink()
rp = OUT / ".resume.iso.part"
rp.write_bytes(DATA[:half])
d = RUN / "resume"; d.mkdir(exist_ok=True)
inp = d / "in.list"
inp.write_text(f"{BASE}/{NAME}\n  out=.resume.iso.part\n  checksum=sha-256={SHA256}\n"
               f"  check-integrity=true\n")
p = subprocess.run(["aria2c", "-i", str(inp), f"--dir={OUT}", "--continue=true",
                    "--auto-file-renaming=false", "--console-log-level=error",
                    "--summary-interval=0"], capture_output=True, text=True)
print(f"  exit={p.returncode}  bytes correct: {rp.read_bytes() == DATA}")
print("  ==> resume works when the server honors Range (our test harness MUST honor it)")

httpd.shutdown()
print(f"\nscratch: {ROOT}")
