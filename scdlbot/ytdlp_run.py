"""yt-dlp with one addition: YouTube's backup video servers. Run it like yt-dlp: python -m scdlbot.ytdlp_run URL ...

The link YouTube gives to a video's file leads to one video server (rr2---sn-aaa.googlevideo.com), and also names a
second group of servers that has the file (mn=sn-aaa,sn-bbb). YouTube's own player switches to it when the first server
doesn't answer, but yt-dlp asks the first one again and again: in December 2026 a whole group was down for days, and every
download sent there failed after 4 minutes. Here each request goes to the backup server if the first one doesn't answer.
"""

import re
import sys
from collections import Counter
from collections.abc import Callable
from urllib.parse import unquote, urlsplit

import yt_dlp
from yt_dlp.networking.common import Request
from yt_dlp.networking.exceptions import HTTPError, ProxyError, TransportError
from yt_dlp.utils import ExtractorError

DOMAIN = ".googlevideo.com"
TIMEOUT = 10  # seconds without an answer before trying the other server (yt-dlp's default is 20)
MAX_MISSES = 2  # times neither server answered before giving up: a new link may lead to other servers (see jobs)
# In the query of a file's link (?mn=a,b&fvip=2) or the path of an HLS segment's (/mn/a%2Cb/fvip/2/):
GROUPS = re.compile(r"[?&/]mn[=/]([^&/]+)")
NUMBER = re.compile(r"[?&/]fvip[=/](\d+)")


def host_of(url: str) -> str:
    return urlsplit(url).hostname or ""


def backup_url(url: str) -> str | None:
    """The same file on the other group of servers its link names; None if it isn't a video server's link or names no other."""
    host = host_of(url)
    if not host.endswith(DOMAIN) or not (groups := GROUPS.search(url)):
        return None
    group = host.removesuffix(DOMAIN).partition("---")[2]
    other = next((name for name in unquote(groups[1]).split(",") if name != group and re.fullmatch(r"[a-z0-9-]+", name)), None)
    if not other:
        return None
    number = match[1] if (match := NUMBER.search(url)) else "1"
    return urlsplit(url)._replace(netloc=f"rr{number}---{other}{DOMAIN}").geturl()


def no_answer(exc: TransportError) -> bool:
    """The video server's fault, not the proxy's: a proxy that works says "Tunnel connection failed" when it can't reach the server."""
    return not isinstance(exc, ProxyError) or "tunnel connection failed" in str(exc).lower()


def with_backup(urlopen: Callable) -> Callable:
    """YoutubeDL.urlopen that asks the backup server when a video server doesn't answer (or refuses: HTTP 403)."""
    silent: set[str] = set()  # servers that didn't answer: asked last from now on (a file is many requests)
    misses: Counter[frozenset[str]] = Counter()

    def patched(self, req):
        url = req if isinstance(req, str) else getattr(req, "url", "")
        if not (backup := backup_url(url)):
            return urlopen(self, req)
        servers = frozenset((host_of(url), host_of(backup)))
        refused = failure = None
        for candidate in sorted((url, backup), key=lambda u: host_of(u) in silent):
            request = Request(candidate) if isinstance(req, str) else req.copy()
            request.url = candidate
            request.extensions["timeout"] = TIMEOUT
            try:
                response = urlopen(self, request)
            except HTTPError as exc:
                if exc.status != 403:
                    raise
                refused = refused or exc
            except TransportError as exc:
                if not no_answer(exc):
                    raise
                failure = exc
                silent.add(host_of(candidate))
                self.to_screen(f"[googlevideo] {host_of(candidate)} doesn't answer")
            else:
                misses[servers] = 0
                return response
        if not failure:
            raise refused
        misses[servers] += 1
        if misses[servers] >= MAX_MISSES:
            raise ExtractorError(f"video servers {' and '.join(sorted(servers))} don't answer", expected=True) from failure
        raise failure  # yt-dlp tries again

    return patched


def main() -> None:
    try:
        yt_dlp.YoutubeDL.urlopen = with_backup(yt_dlp.YoutubeDL.urlopen)
    except AttributeError as exc:  # yt-dlp changed: go without
        print(f"WARNING: no backup video servers: {exc}", file=sys.stderr)
    yt_dlp.main()


if __name__ == "__main__":
    main()
