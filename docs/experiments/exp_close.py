"""Close the remaining unknowns for real.

A. gpgv over a REAL multi-hundred-MB ISO with a REAL detached sig under the REAL pinned key.
   antix:core is signature_target=image and the smallest such entry (~645 MB).
   Downloads it with aria2c -> dogfoods the HTTP wave against a real mirror at the same time.
B. Magnet two-phase materialise (--bt-metadata-only --bt-save-metadata) on Arch's real magnet.
C. --bt-stop-timeout on a peerless torrent -> does the BT stall-abort actually fire?
D. Two concurrent aria2c RPC processes on one box.
"""
import hashlib, json, os, re, secrets, socket, subprocess, sys, tempfile, time
import urllib.request
from pathlib import Path

R = json.load(open("/Users/andy/Projects/distro-iso-feed/feed/latest.json"))["releases"]
ROOT = Path(tempfile.mkdtemp(prefix="aria2close-")); OUT = ROOT / "out"; OUT.mkdir()
UA = {"User-Agent": "distro-iso-feed-downloader/0"}


def get(u):
    return urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=60).read()


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


ALGO = {"sha256": "sha-256", "sha512": "sha-512", "md5": "md5", "sha1": "sha-1"}

print("=" * 78)
print("A. gpgv over a REAL ISO (antix:core, signature_target=image)")
e = R["antix:core"]
part = f".{e['filename']}.deadbeef.part"
print(f"   file      : {e['filename']}")
print(f"   checksum  : {e['checksum_algo']}={(e['checksum'] or '')[:24]}…")
print(f"   sig       : {e['signature_url']}")
print(f"   key       : {e['signing_key_url']}")
print(f"   pinned fpr: {e['signing_key_fingerprint']}")

inp = ROOT / "http.list"
lines = [e["download_url"], f"  out={part}", "  check-integrity=true"]
if e["checksum"]:
    lines.insert(2, f"  checksum={ALGO[e['checksum_algo']]}={e['checksum']}")
inp.write_text("\n".join(lines) + "\n")

t0 = time.time()
p = subprocess.run(
    ["aria2c", "-i", str(inp), f"--dir={OUT}", "-j1", "--max-connection-per-server=1",
     "--split=1", "--continue=true", "--auto-file-renaming=false", "--max-tries=2",
     "--retry-wait=5", "--max-file-not-found=1", "--connect-timeout=15", "--timeout=60",
     "--follow-torrent=false", "--file-allocation=none", "--summary-interval=0",
     "--console-log-level=warn"],
    capture_output=True, text=True, timeout=1800)
dt = time.time() - t0
iso = OUT / part
print(f"   aria2 exit={p.returncode} in {dt:.0f}s  ->  "
      f"{'DOWNLOADED ' + str(iso.stat().st_size) + 'B' if iso.exists() else 'MISSING'}")
if p.returncode != 0:
    print(f"   stderr: {(p.stdout + p.stderr)[:300]}")

if iso.exists():
    # aria2 already validated the checksum (exit 0). Now the part it CANNOT do: gpg.
    key = get(e["signing_key_url"])
    sig = get(e["signature_url"])
    print(f"   fetched key={len(key)}B sig={len(sig)}B")

    home = tempfile.mkdtemp(); Path(home).chmod(0o700)
    env = {**os.environ, "GNUPGHOME": home}
    kr = str(Path(home) / "pin.gpg")
    imp = subprocess.run(["gpg", "--batch", "--no-tty", "--no-autostart", "--with-colons",
                          "--no-default-keyring", "--keyring", kr, "--import"],
                         input=key, capture_output=True, env=env)
    show = subprocess.run(["gpg", "--batch", "--no-tty", "--with-colons", "--show-keys"],
                          input=key, capture_output=True, env=env)
    fprs = re.findall(r"^fpr:*([0-9A-Fa-f]{40}):", show.stdout.decode("utf8", "replace"), re.M)
    pin_ok = bool(fprs) and fprs[0].upper() == e["signing_key_fingerprint"].upper()
    print(f"   fingerprint pin: {'MATCH' if pin_ok else 'FAIL'}  ({fprs[0] if fprs else '—'})")

    sp = Path(home) / "a.sig"; sp.write_bytes(sig)
    t1 = time.time()
    # THE test: gpgv against the multi-hundred-MB file IN PLACE, never copied.
    v = subprocess.run(["gpgv", "--keyring", kr, str(sp), str(iso)],
                       capture_output=True, env=env, timeout=300)
    print(f"   gpgv over the real {iso.stat().st_size // 1_000_000} MB ISO: "
          f"{'GOOD' if v.returncode == 0 else 'BAD'}  ({time.time()-t1:.1f}s)")
    for ln in v.stderr.decode("utf8", "replace").strip().splitlines():
        print(f"     | {ln}")

    # and prove a flipped byte is caught
    bad = OUT / "tampered.iso"
    b = bytearray(iso.read_bytes()); b[len(b) // 2] ^= 0xFF; bad.write_bytes(bytes(b))
    v2 = subprocess.run(["gpgv", "--keyring", kr, str(sp), str(bad)],
                        capture_output=True, env=env, timeout=300)
    print(f"   gpgv over a 1-byte-flipped copy: "
          f"{'BAD (correct!)' if v2.returncode != 0 else 'GOOD -- CATASTROPHE, no integrity!'}")
    bad.unlink()

print()
print("=" * 78)
print("B. Magnet two-phase: --bt-metadata-only --bt-save-metadata  (Arch's real magnet)")
mag = R["arch:iso"]["magnet_uri"]
print(f"   trackers in magnet: {mag.count('&tr=')}  (spec 3 says Arch's magnet is trackerless)")
md = ROOT / "meta"; md.mkdir()
t0 = time.time()
p = subprocess.run(
    ["aria2c", mag, f"--dir={md}", "--bt-metadata-only=true", "--bt-save-metadata=true",
     "--enable-dht=true", "--bt-stop-timeout=120", "--seed-time=0",
     "--summary-interval=0", "--console-log-level=warn"],
    capture_output=True, text=True, timeout=180)
got = list(md.glob("*.torrent"))
print(f"   exit={p.returncode} in {time.time()-t0:.0f}s -> {[f.name for f in got] or 'NO .torrent'}")
if got:
    tb = got[0].read_bytes()
    i = tb.find(b"4:info") + 6
    # crude span: reuse the same walker as exp_torrent
    def bdec(b, i=0):
        c = b[i:i+1]
        if c == b"d":
            i += 1
            while b[i:i+1] != b"e":
                _, i = bdec(b, i); _, i = bdec(b, i)
            return None, i + 1
        if c == b"l":
            i += 1
            while b[i:i+1] != b"e":
                _, i = bdec(b, i)
            return None, i + 1
        if c == b"i":
            return None, b.index(b"e", i) + 1
        j = b.index(b":", i); n = int(b[i:j]); return None, j + 1 + n
    _, end = bdec(tb, i)
    ih = hashlib.sha1(tb[i:end]).hexdigest()
    print(f"   materialised info_hash: {ih}")
    print(f"   feed info_hash        : {R['arch:iso']['info_hash']}")
    print(f"   ==> {'MATCH — two-phase magnet path WORKS' if ih == R['arch:iso']['info_hash'] else 'MISMATCH!'}")

print()
print("=" * 78)
print("C. --bt-stop-timeout on a PEERLESS torrent -> does the BT stall-abort fire?")
# a well-formed torrent for a random infohash: nobody has it, no peers will ever appear
fake = ROOT / "peerless.torrent"
def benc(o):
    if isinstance(o, int): return b"i%de" % o
    if isinstance(o, bytes): return b"%d:%s" % (len(o), o)
    if isinstance(o, dict):
        return b"d" + b"".join(benc(k) + benc(v) for k, v in sorted(o.items())) + b"e"
    raise TypeError
info = {b"name": b"nonexistent.iso", b"piece length": 262144,
        b"pieces": os.urandom(20), b"length": 262144}
fake.write_bytes(benc({b"info": info}))
t0 = time.time()
p = subprocess.run(
    ["aria2c", str(fake), f"--dir={OUT}", "--enable-dht=false", "--bt-enable-lpd=false",
     "--enable-peer-exchange=false", "--seed-time=0", "--bt-stop-timeout=20",
     "--summary-interval=0", "--console-log-level=warn"],
    capture_output=True, text=True, timeout=120)
dt = time.time() - t0
print(f"   exit={p.returncode} after {dt:.0f}s  (bt-stop-timeout=20)")
print(f"   ==> {'STALL-ABORT FIRES' if dt < 45 else 'DID NOT ABORT -- torrent wave could hang forever!'}")

print()
print("=" * 78)
print("D. Two concurrent aria2c RPC processes (the HTTP + torrent waves)")
procs, ports = [], []
for i in range(2):
    port = free_port(); sec = secrets.token_hex(8)
    cf = ROOT / f"c{i}.conf"; cf.write_text(f"rpc-secret={sec}\n"); cf.chmod(0o600)
    pr = subprocess.Popen(["aria2c", f"--conf-path={cf}", "--enable-rpc=true",
                           "--rpc-listen-all=false", f"--rpc-listen-port={port}",
                           f"--dir={OUT}", "--console-log-level=error"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          start_new_session=True)
    procs.append((pr, port, sec)); ports.append(port)
time.sleep(2)
alive = []
for pr, port, sec in procs:
    body = json.dumps({"jsonrpc": "2.0", "id": "1", "method": "aria2.getVersion",
                       "params": [f"token:{sec}"]}).encode()
    try:
        rq = urllib.request.Request(f"http://127.0.0.1:{port}/jsonrpc", data=body,
                                    headers={"Content-Type": "application/json"})
        v = json.load(urllib.request.urlopen(rq, timeout=5))["result"]["version"]
        alive.append(f"port {port}: aria2 {v}")
    except Exception as ex:
        alive.append(f"port {port}: FAIL {ex}")
for a in alive:
    print(f"   {a}")
print(f"   ==> {'BOTH RPC SERVERS UP — the two-wave design works' if all('aria2' in a for a in alive) else 'PROBLEM'}")
for pr, _, _ in procs:
    pr.kill()

print(f"\nscratch: {ROOT}")
