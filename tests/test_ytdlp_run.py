from types import SimpleNamespace

import pytest
from yt_dlp.networking.common import Request
from yt_dlp.networking.exceptions import HTTPError, ProxyError, TransportError
from yt_dlp.utils import ExtractorError

from scdlbot.ytdlp_run import TIMEOUT, backup_url, host_of, with_backup

FIRST, BACKUP = "rr2---sn-aaa.googlevideo.com", "rr5---sn-bbb.googlevideo.com"
URL = f"https://{FIRST}/videoplayback?id=x&mn=sn-aaa%2Csn-bbb&fvip=5&sig=y"


@pytest.mark.parametrize(
    ("url", "host"),
    [
        (URL, BACKUP),
        (f"https://{FIRST}/videoplayback/id/x/mn/sn-aaa%2Csn-bbb/fvip/5/file/seg.ts", BACKUP),  # an HLS segment
        (f"https://{FIRST}/videoplayback?mn=sn-aaa", None),  # no second group
        (f"https://{FIRST}/videoplayback?mn=sn-aaa%2Cevil.com%2Fx", None),
        ("https://www.youtube.com/watch?v=x&mn=sn-aaa%2Csn-bbb", None),
    ],
)
def test_backup_url(url, host):
    backup = backup_url(url)
    assert (backup and host_of(backup)) == host
    assert not backup or backup.partition(".com/")[2] == url.partition(".com/")[2]


class FakeYDL:
    """answers: {host: what it raises, or None to answer}"""

    def __init__(self, answers):
        self.answers, self.asked, self.lines = answers, [], []

    def plain(self, req):
        url = req if isinstance(req, str) else req.url
        self.asked.append(host_of(url))
        if error := self.answers.get(host_of(url)):
            raise error
        return SimpleNamespace(url=url, timeout=None if isinstance(req, str) else req.extensions.get("timeout"))

    def to_screen(self, line):
        self.lines.append(line)


def refused() -> HTTPError:
    return HTTPError(SimpleNamespace(status=403, reason="Forbidden", close=lambda: None))


def test_backup_server_is_asked_and_remembered():
    ydl = FakeYDL({FIRST: TransportError("Read timed out.")})
    urlopen = with_backup(FakeYDL.plain)
    request = Request(URL, headers={"Range": "bytes=0-9"})
    response = urlopen(ydl, request)
    assert host_of(response.url) == BACKUP and response.timeout == TIMEOUT
    assert request.url == URL and "timeout" not in request.extensions  # yt-dlp's own request is left alone
    urlopen(ydl, request)
    assert ydl.asked == [FIRST, BACKUP, BACKUP]  # the next piece doesn't wait for the silent server again


def test_gives_up_when_neither_server_answers():
    ydl = FakeYDL({FIRST: TransportError("Read timed out."), BACKUP: TransportError("Read timed out.")})
    urlopen = with_backup(FakeYDL.plain)
    with pytest.raises(TransportError):
        urlopen(ydl, Request(URL))  # yt-dlp tries again
    with pytest.raises(ExtractorError, match="don't answer"):
        urlopen(ydl, Request(URL))  # and this it doesn't


def test_refusals_and_other_errors():
    ydl = FakeYDL({FIRST: refused()})
    assert host_of(with_backup(FakeYDL.plain)(ydl, Request(URL)).url) == BACKUP
    ydl = FakeYDL({FIRST: refused(), BACKUP: refused()})
    with pytest.raises(HTTPError):
        with_backup(FakeYDL.plain)(ydl, Request(URL))
    ydl = FakeYDL({FIRST: TransportError("Read timed out."), BACKUP: refused()})
    with pytest.raises(TransportError):  # not HTTP 403, which would count as YouTube limiting the account
        with_backup(FakeYDL.plain)(ydl, Request(URL))
    ydl = FakeYDL({FIRST: ProxyError("Connection refused")})
    with pytest.raises(ProxyError):
        with_backup(FakeYDL.plain)(ydl, Request(URL))
    assert ydl.asked == [FIRST]  # the proxy is down: no server would answer
    ydl = FakeYDL({FIRST: ProxyError("Tunnel connection failed: 500 Unable to connect")})
    assert host_of(with_backup(FakeYDL.plain)(ydl, Request(URL)).url) == BACKUP


def test_other_requests_are_untouched():
    ydl = FakeYDL({})
    response = with_backup(FakeYDL.plain)(ydl, Request("https://www.youtube.com/watch?v=x"))
    assert response.timeout is None and ydl.asked == ["www.youtube.com"]


def test_yt_dlp_still_has_what_is_replaced():
    import yt_dlp

    assert callable(yt_dlp.YoutubeDL.urlopen)
