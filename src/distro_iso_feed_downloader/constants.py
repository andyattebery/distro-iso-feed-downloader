"""Constants shared across every HTTP client in the program.

`USER_AGENT` is not politeness -- it is load-bearing, and it is one constant precisely so
that httpx and aria2c cannot drift apart.

SourceForge hosts **21 of the feed's 104 entries** (garuda x10, mx x4, antix x2, cachyos
x2, q4os x2, bluestar), and it inspects the User-Agent:

    aria2/1.37.0  (aria2's default)  -> HTTP 403 Forbidden
    Mozilla/5.0   (browser-ish)      -> HTTP 200, and the body is a 141 KB HTML
                                        interstitial page, NOT the ISO
    a neutral product token          -> HTTP 206, application/octet-stream, redirected
                                        to a real mirror

So aria2's default kills a fifth of the feed, and the obvious "pretend to be a browser"
fix is *worse* than useless: it lands an HTML page on disk named `.iso`. The checksum
would eventually catch that, but as an integrity hard-stop -- a baffling way to discover
a User-Agent bug.

aria2c is also not the only thing making requests. httpx fetches the feed, the `.torrent`,
the signing key, the signature, the signed checksum file and the size probe -- and antiX's
and MX's `signature_url` are themselves on SourceForge. Both clients get this string.
"""

from __future__ import annotations

USER_AGENT = (
    "distro-iso-feed-downloader/1.0 "
    "(+https://github.com/andyattebery/distro-iso-feed-downloader)"
)
