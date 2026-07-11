"""Empirically verify the aria2c HTTP claims the plan rests on."""
import functools, hashlib, http.server, json, os, secrets, shutil, socket
import subprocess, sys, tempfile, threading, time, urllib.request
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="aria2exp-"))
SRV = ROOT / "srv"; OUT = ROOT / "out"; RUN = ROOT / "run"
for d in (SRV, OUT, RUN): d.mkdir()

DATA = os.urandom(5 * 1024 * 1024)
(SRV / "test.iso").write_bytes(DATA)
GOOD_SHA256 = hashlib.sha256(DATA).hexdigest()
GOOD_MD5 = hashlib.md5(DATA).hexdigest()
BAD = "0" * 64


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a): pass


PORT = free_port()
httpd = http.server.ThreadingHTTPServer(
    ("127.0.0.1", PORT), functools.partial(Quiet, directory=str(SRV)))
threading.Thread(target=httpd.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{PORT}"


def rpc(port, secret, method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": "1", "method": method,
                       "params": [f"token:{secret}", *params]}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/jsonrpc", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.load(r)


def run(name, lines, extra=()):
    """Run one aria2c wave with RPC, poll tellStatus for every gid, return results."""
    for f in OUT.iterdir(): pass
    d = RUN / name; d.mkdir(exist_ok=True)
    inp = d / "in.list"; inp.write_text("\n".join(lines) + "\n")
    secret = secrets.token_hex(8); port = free_port()
    conf = d / "aria2.conf"; conf.write_text(f"rpc-secret={secret}\n")
    conf.chmod(0o600)
    argv = ["aria2c", f"--conf-path={conf}", "-i", str(inp), f"--dir={OUT}",
            "--enable-rpc=true", "--rpc-listen-all=false", f"--rpc-listen-port={port}",
            "-j3", "--max-connection-per-server=1", "--split=1",
            "--continue=true", "--auto-file-renaming=false", "--check-integrity=true",
            "--max-tries=2", "--retry-wait=1", "--max-file-not-found=1",
            "--connect-timeout=5", "--timeout=10", "--follow-torrent=false",
            "--file-allocation=none", "--console-log-level=error", "--summary-interval=0",
            *extra]
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, start_new_session=True)
    gids = [ln.split("gid=")[1].strip() for ln in lines if "gid=" in ln]
    results, deadline = {}, time.time() + 60
    time.sleep(1.0)
    while len(results) < len(gids) and time.time() < deadline:
        for g in gids:
            if g in results: continue
            try:
                st = rpc(port, secret, "aria2.tellStatus",
                         [g, ["gid", "status", "errorCode", "errorMessage", "files"]])["result"]
            except Exception:
                continue
            if st["status"] in ("complete", "error", "removed"):
                results[g] = st
        time.sleep(0.3)
    try: rpc(port, secret, "aria2.shutdown", [])
    except Exception: pass
    try: out, _ = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill(); out = ""
    return results, proc.returncode, out


def gid(n): return hashlib.sha1(n.encode()).hexdigest()[:16]


print("=" * 78)
print("EXP 1  good sha256 + out=<.part name> + gid=   ->  expect complete, exact name")
g = gid("good")
r, rc, out = run("good", [
    f"{BASE}/test.iso", f"  gid={g}",
    "  out=.test.iso.abc12345.part", f"  checksum=sha-256={GOOD_SHA256}",
    "  check-integrity=true"])
st = r.get(g, {})
print(f"  status={st.get('status')!r} errorCode={st.get('errorCode')!r} aria2 exit={rc}")
print(f"  .part on disk: {(OUT/'.test.iso.abc12345.part').exists()}  "
      f"ctrl: {(OUT/'.test.iso.abc12345.part.aria2').exists()}")
print(f"  bytes match source: {(OUT/'.test.iso.abc12345.part').read_bytes() == DATA}")
print(f"  dir listing: {sorted(p.name for p in OUT.iterdir())}")

print()
print("=" * 78)
print("EXP 2  WRONG checksum  ->  plan claims errorCode == '32'")
for p in OUT.iterdir(): p.unlink()
g = gid("bad")
r, rc, out = run("bad", [
    f"{BASE}/test.iso", f"  gid={g}",
    "  out=.bad.iso.part", f"  checksum=sha-256={BAD}", "  check-integrity=true"])
st = r.get(g, {})
print(f"  status={st.get('status')!r} errorCode={st.get('errorCode')!r} aria2 exit={rc}")
print(f"  errorMessage={st.get('errorMessage')!r}")
print(f"  dir listing: {sorted(p.name for p in OUT.iterdir())}")

print()
print("=" * 78)
print("EXP 3  404 with --max-file-not-found=1  ->  plan claims errorCode == '3', no retry loop")
for p in OUT.iterdir(): p.unlink()
g = gid("404")
t0 = time.time()
r, rc, out = run("404", [
    f"{BASE}/nope.iso", f"  gid={g}", "  out=.nope.iso.part"])
st = r.get(g, {})
print(f"  status={st.get('status')!r} errorCode={st.get('errorCode')!r} aria2 exit={rc}")
print(f"  errorMessage={st.get('errorMessage')!r}")
print(f"  elapsed={time.time()-t0:.1f}s (a retry loop would add --retry-wait=1 per try)")

print()
print("=" * 78)
print("EXP 4  md5 checksum  ->  does aria2 accept `checksum=md5=` ? (4 feed entries need it)")
for p in OUT.iterdir(): p.unlink()
g = gid("md5")
r, rc, out = run("md5", [
    f"{BASE}/test.iso", f"  gid={g}", "  out=.md5.iso.part",
    f"  checksum=md5={GOOD_MD5}", "  check-integrity=true"])
st = r.get(g, {})
print(f"  status={st.get('status')!r} errorCode={st.get('errorCode')!r} aria2 exit={rc}")

print()
print("=" * 78)
print("EXP 5  NO checksum= line at all (tails/anduinos)  ->  must still complete")
for p in OUT.iterdir(): p.unlink()
g = gid("nocs")
r, rc, out = run("nocs", [f"{BASE}/test.iso", f"  gid={g}", "  out=.nocs.iso.part"])
st = r.get(g, {})
print(f"  status={st.get('status')!r} errorCode={st.get('errorCode')!r} aria2 exit={rc}")

print()
print("=" * 78)
print("EXP 6  resume from a truncated .part  ->  must resume, not restart")
for p in OUT.iterdir(): p.unlink()
part = OUT / ".resume.iso.part"
part.write_bytes(DATA[: 2 * 1024 * 1024])   # half a file, no .aria2 control file
g = gid("resume")
r, rc, out = run("resume", [
    f"{BASE}/test.iso", f"  gid={g}", "  out=.resume.iso.part",
    f"  checksum=sha-256={GOOD_SHA256}", "  check-integrity=true"])
st = r.get(g, {})
f0 = st.get("files", [{}])[0]
print(f"  status={st.get('status')!r} errorCode={st.get('errorCode')!r}")
print(f"  completedLength={f0.get('completedLength')} totalLength={f0.get('totalLength')}")
print(f"  final bytes correct: {part.read_bytes() == DATA}")
print("  NOTE: with no .aria2 control file aria2 may restart. Watch completedLength.")

print()
print(f"scratch: {ROOT}")
httpd.shutdown()
