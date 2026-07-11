"""Remaining unknowns, all network-shaped:
  1. Do the feed's download_urls honor Range?  (resume + the whole .part story depends on it)
  2. Does HEAD give Content-Length?            (disk preflight for the 77 null-size entries)
  3. Do torrent_urls fetch, and does the bencoded info_hash match the feed's?
"""
import hashlib, json, urllib.request
from concurrent.futures import ThreadPoolExecutor

R = json.load(open("/Users/andy/Projects/distro-iso-feed/feed/latest.json"))["releases"]
UA = {"User-Agent": "distro-iso-feed-downloader/0 (+experiment)"}


def probe_http(item):
    k, e = item
    url = e["download_url"]
    try:
        req = urllib.request.Request(url, headers={**UA, "Range": "bytes=0-1023"})
        with urllib.request.urlopen(req, timeout=25) as r:
            status = r.status
            cr = r.headers.get("Content-Range")
            cl = r.headers.get("Content-Length")
            ar = r.headers.get("Accept-Ranges")
            n = len(r.read(4096))
        return k, status, cr, cl, ar, n, e["size"], None
    except Exception as ex:
        return k, None, None, None, None, 0, e["size"], f"{type(ex).__name__}: {ex}"[:50]


http_entries = [(k, e) for k, e in R.items() if e["download_url"]]
SAMPLE = ["debian:netinst", "fedora:workstation", "ubuntu:desktop-lts", "arch:iso",
          "opensuse:tumbleweed-dvd", "mint:cinnamon", "bazzite:deck", "nixos:graphical",
          "manjaro:kde", "pop-os:nvidia", "tails:iso", "void:base", "freebsd:disc1",
          "batocera:x86_64", "q4os:plasma", "mx:xfce", "antix:core", "minios:standard"]
sample = [(k, R[k]) for k in SAMPLE if R[k]["download_url"]]

print("1+2. RANGE SUPPORT (resume) and CONTENT-LENGTH (disk preflight)")
print(f"{'key':24} {'st':>3} {'range?':7} {'size hdr':>13} {'feed size':>13}  note")
print("-" * 88)
no_range, no_len = [], []
with ThreadPoolExecutor(8) as ex:
    for k, st, cr, cl, ar, n, feed_sz, err in ex.map(probe_http, sample):
        if err:
            print(f"{k:24} {'—':>3} {'ERR':7} {'':>13} {'':>13}  {err}")
            continue
        ranged = st == 206 or bool(cr)
        total = None
        if cr and "/" in cr:
            total = cr.rsplit("/", 1)[1]
        elif st == 200 and cl:
            total = cl
        if not ranged:
            no_range.append(k)
        if not total or not total.isdigit():
            no_len.append(k)
        flag = "" if ranged else "  <-- NO RANGE: cannot resume!"
        fs = str(feed_sz) if feed_sz else "null"
        print(f"{k:24} {st:>3} {'206 OK' if ranged else 'NO':7} {str(total):>13} {fs:>13}{flag}")

print()
print(f"  ==> no Range support: {no_range or 'none'}")
print(f"  ==> no derivable size: {no_len or 'none'}")

print()
print("3. TORRENTS: fetch .torrent, bencode-parse, compare info_hash to the feed")
print(f"{'key':26} {'fetch':>9} {'info_hash matches feed':24} name-in-torrent == feed filename?")
print("-" * 100)


def bdec(b, i=0):
    if b[i:i + 1] == b"d":
        i += 1; d = {}
        while b[i:i + 1] != b"e":
            k, i = bdec(b, i); v, i = bdec(b, i); d[k] = v
        return d, i + 1
    if b[i:i + 1] == b"l":
        i += 1; L = []
        while b[i:i + 1] != b"e":
            v, i = bdec(b, i); L.append(v)
        return L, i + 1
    if b[i:i + 1] == b"i":
        j = b.index(b"e", i); return int(b[i + 1:j]), j + 1
    j = b.index(b":", i); n = int(b[i:j]); return b[j + 1:j + 1 + n], j + 1 + n


def info_span(b):
    """Byte span of the info dict — must hash the ORIGINAL bytes, not a re-encode."""
    key = b.find(b"4:info")
    i = key + 6
    _, end = bdec(b, i)
    return i, end


for k, e in sorted(R.items()):
    if not e["torrent_url"]:
        continue
    try:
        req = urllib.request.Request(e["torrent_url"], headers=UA)
        with urllib.request.urlopen(req, timeout=25) as r:
            tb = r.read(5_000_000)
        t, _ = bdec(tb)
        lo, hi = info_span(tb)
        ih = hashlib.sha1(tb[lo:hi]).hexdigest()
        info = t[b"info"]
        name = info[b"name"].decode()
        multi = b"files" in info
        ok = ih == e["info_hash"]
        nm = "yes" if name == e["filename"] else f"NO ({name})"
        print(f"{k:26} {len(tb):>7}B  {('MATCH' if ok else 'MISMATCH!'):24} "
              f"{nm}{'  [MULTI-FILE]' if multi else ''}")
    except Exception as ex:
        print(f"{k:26} {'ERR':>9}  {type(ex).__name__}: {str(ex)[:40]}")
