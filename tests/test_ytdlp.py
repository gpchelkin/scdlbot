from pathlib import Path

import pytest

from scdlbot.config import Config
from scdlbot.ytdlp import build_command, classify_error, command_for_logs, to_item


@pytest.mark.parametrize(
    ("line", "code"),
    [
        ("ERROR: [youtube] aaaaaaaaaaa: This video is unavailable", "unavailable"),
        ("ERROR: [generic] nothing: Unable to download webpage: HTTP Error 404: Not Found", "unavailable"),
        ("ERROR: [generic] Unsupported URL: https://example.com/", "unsupported"),
        ("ERROR: [youtube] x: Sign in to confirm you're not a bot. Use --cookies-from-browser", "blocked"),
        ("ERROR: [youtube] x: Private video. Sign in if you've been granted access to this video", "login"),
        ("ERROR: [instagram:story] 4019824129981216758: Unable to extract user id; please report this issue on", "login"),
        ("ERROR: [soundcloud] a/b: Unable to download JSON metadata: HTTP Error 403: Forbidden (caused by <HTTPError 403: Forbidden>)", "blocked"),
        ("ERROR: [instagram:story] x: Unable to download webpage: HTTP Error 429: Too Many Requests", "blocked"),
        ("ERROR: [TikTok] 1: Your IP address is blocked from accessing this post", "blocked"),
        ("ERROR: [soundcloud] a/b: Unable to download JSON metadata: HTTPSConnection(host='api-v2.soundcloud.com', port=443): Failed to resolve", "network"),
        ("ERROR: [TikTok] 1: Unable to download webpage: Failed to perform, curl: (45) Could not bind to '::' with errno 11", "network"),
        ("ERROR: [youtube] x: The uploader has not made this video available in your country", "region"),
        ("ERROR: [youtube] x: This live event will begin in 3 hours", "live"),
        ("[download] File is larger than max-filesize (4907257 bytes > 3145728 bytes). Aborting.", "too_large"),
        ("ERROR: [soundcloud] 1452743425: This video is DRM protected", "drm"),
        ("ERROR: [youtube] skRNFh-IEq8: Requested format is not available. Use --list-formats for a list of available formats", "formats"),
        ("ERROR: [Instagram] Dd6dW9HxKkh: This content isn't available to everyone: It can't be seen by certain audiences.", "restricted"),
        ("ERROR: [youtube] x: Sign in to confirm your age. This video may be inappropriate for some users.", "restricted"),
        (
            "ERROR: [youtube] 1E3usks-vRs: Video unavailable. This content isn't available, try again later. Your account has been rate-limited by YouTube for up to an hour.",
            "blocked",
        ),
        ("ERROR: [Bandcamp:album] travel: The page doesn't contain any tracks; please report this issue on  https://github.com/yt-dlp/yt-dlp/issues?q= ", "unavailable"),
        ('ERROR: [Bandcamp] Extractor failed to obtain "id"; please report this issue on  https://github.com/yt-dlp/yt-dlp/issues?q= ', "unavailable"),
        ('ERROR: [youtube] x: Extractor failed to obtain "id"; please report this issue', "failed"),  # only Bandcamp's means nothing to play
        ("ERROR: video servers rr1---sn-a.googlevideo.com and rr1---sn-b.googlevideo.com don't answer", "stalled"),
        ("ERROR: \r[download] Got error: HTTPSConnectionPool(host='x', port=443): Read timed out. (read timeout=20.0). Giving up after 10 retries", "stalled"),
        ("ERROR: something else entirely", "failed"),
        ("WARNING: [youtube] Some formats are unavailable", "failed"),  # warnings don't count
    ],
)
def test_classify_error(line, code):
    assert classify_error([line]) == code


def test_build_command():
    cfg = Config(max_playlist_items=7, ytdlp_args=("--js-runtimes", "node"))
    audio = build_command("https://youtu.be/x", "audio", Path("/tmp/job"), cfg, ["--proxy", "http://p"])
    assert audio[1:3] == ["-m", "scdlbot.ytdlp_run"]
    assert "-x" in audio and "1:7" in audio
    assert audio[-4:] == ["--proxy", "http://p", "--js-runtimes", "node"]
    video = build_command("https://x.com/u/status/1", "video", Path("/tmp/job"), cfg, [])
    assert "-x" not in video and "--merge-output-format" in video
    assert video[video.index("--cache-dir") + 1] == str(cfg.dl_dir / "cache")  # not ~/.cache, so HOME isn't needed
    assert video[video.index("--extractor-args") + 1] == "generic:impersonate"  # pages behind Cloudflare


def test_to_item_splits_artist_from_title():
    item = to_item({"filepath": "/a.m4a", "title": "JK FLESH - Static Demon", "uploader": "Falling Ethics", "duration": 311.04}, "audio")
    assert (item.performer, item.title, item.duration) == ("JK FLESH", "Static Demon", 311)
    item = to_item({"filepath": "/a.mp3", "track": "Nuff Respect", "artist": "Shitmat", "playlist_index": 1, "playlist_count": 3}, "audio")
    assert (item.performer, item.title, item.playlist_index) == ("Shitmat", "Nuff Respect", 1)


# Real yt-dlp output (shortened) for an Instagram carousel: photo, video, photo; photos also fail as "No video formats".
CAROUSEL_OUTPUT = r"""
import json, sys
d = sys.argv[1]
def out(**kw): print(json.dumps(kw), flush=True)
print("WARNING: No video formats found!", file=sys.stderr)
out(__files_to_move={f"{d}/001.jpg": f"{d}/001.jpg"}, playlist_index=1, playlist_count=3, channel="gpchelkin", uploader="George Pchelkin")
print("ERROR: [Instagram] B5P4Ammnc0d: No video formats found!", file=sys.stderr)
out(format_id="dash-1v+dash-2a", __files_to_move={f"{d}/002.jpg": f"{d}/002.jpg"}, playlist_index=2, playlist_count=3, channel="gpchelkin")
out(filepath=f"{d}/002.mp4", playlist_index=2, playlist_count=3, vcodec="avc1.4d401f", width=720, height=720, channel="gpchelkin", uploader="George Pchelkin")
out(__files_to_move={f"{d}/003.jpg": f"{d}/003.jpg"}, playlist_index=3, playlist_count=3, channel="gpchelkin", uploader="George Pchelkin")
print("ERROR: [Instagram] B5P4AmqHj0c: No video formats found!", file=sys.stderr)
sys.exit(int(sys.argv[2]))
"""


async def run_fake_ytdlp(monkeypatch, tmp_path, exit_code=1, extra_error=None, script=CAROUSEL_OUTPUT, url="https://www.instagram.com/p/x/"):
    import sys

    from scdlbot import ytdlp

    script = script + (f'print("{extra_error}", file=sys.stderr)\n' if extra_error else "")
    script = script.replace("sys.exit(int(sys.argv[2]))\n", "") + "sys.exit(int(sys.argv[2]))\n"
    monkeypatch.setattr(ytdlp, "build_command", lambda *a, **k: [sys.executable, "-c", script, str(tmp_path), str(exit_code)])
    return [info async for info in ytdlp.download(url, "video", tmp_path, Config(), photos=True)]


async def test_download_yields_photos_and_videos_in_order(monkeypatch, tmp_path):
    infos = await run_fake_ytdlp(monkeypatch, tmp_path)  # exit code 1 only because of the photos: not an error
    assert [(Path(i["filepath"]).name, bool(i.get("_photo"))) for i in infos] == [("001.jpg", True), ("002.mp4", False), ("003.jpg", True)]
    items = [to_item(info, "video", "Instagram") for info in infos]
    assert [i.kind for i in items] == ["photo", "video", "photo"]
    assert (items[0].author_name, items[0].author_handle, items[0].author_url) == ("George Pchelkin", "gpchelkin", "https://www.instagram.com/gpchelkin/")


async def test_download_still_reports_real_errors_next_to_photos(monkeypatch, tmp_path):
    from scdlbot.ytdlp import DownloadError

    with pytest.raises(DownloadError) as error:  # the carousel has a fourth entry, which didn't come
        await run_fake_ytdlp(monkeypatch, tmp_path, extra_error="ERROR: [Instagram] zzz: Video unavailable", script=CAROUSEL_OUTPUT.replace("playlist_count=3", "playlist_count=4"))
    assert error.value.code == "unavailable"


# yt-dlp reports an empty HLS fragment, downloads it again and finishes the file, but still exits with 1:
DATA_BLOCKS_OUTPUT = r"""
import json, sys
d = sys.argv[1]
print("ERROR: Did not get any data blocks", file=sys.stderr)
print(json.dumps({"filepath": f"{d}/1.m4a", "title": "Track"}), flush=True)
sys.exit(int(sys.argv[2]))
"""


async def test_errors_yt_dlp_gets_past_dont_fail_a_complete_download(monkeypatch, tmp_path):
    from scdlbot.ytdlp import DownloadError

    infos = await run_fake_ytdlp(monkeypatch, tmp_path, script=DATA_BLOCKS_OUTPUT, url="https://soundcloud.com/a/b")
    assert [Path(i["filepath"]).name for i in infos] == ["1.m4a"]
    playlist = DATA_BLOCKS_OUTPUT.replace('"title": "Track"', '"title": "Track", "playlist_index": 1, "playlist_count": 2')
    with pytest.raises(DownloadError):  # the second track didn't come
        await run_fake_ytdlp(monkeypatch, tmp_path, script=playlist, url="https://soundcloud.com/a/sets/b")


# yt-dlp dies (or finds nothing) without an ERROR line: the error says how far it got, and it's unexplained
SILENT_OUTPUT = r"""
import sys
print("[Bandcamp:album] Extracting URL: https://burial.bandcamp.com/album/shy-occult", file=sys.stderr)
print("[Bandcamp:album] shy-occult: Downloading webpage", file=sys.stderr)
sys.exit(int(sys.argv[2]))
"""


async def test_download_without_an_error_line_says_how_far_yt_dlp_got(monkeypatch, tmp_path):
    from scdlbot.ytdlp import DownloadError

    with pytest.raises(DownloadError) as error:
        await run_fake_ytdlp(monkeypatch, tmp_path, exit_code=-9 % 256, script=SILENT_OUTPUT, url="https://burial.bandcamp.com/album/shy-occult")
    assert (error.value.code, error.value.unexplained) == ("failed", True)
    assert "exited with 247 and no error line" in str(error.value) and "shy-occult: Downloading webpage" in str(error.value)
    with pytest.raises(DownloadError) as error:  # exit code 0, but nothing came
        await run_fake_ytdlp(monkeypatch, tmp_path, exit_code=0, script=SILENT_OUTPUT)
    assert error.value.unexplained
    with pytest.raises(DownloadError) as error:  # an ERROR line explains it
        await run_fake_ytdlp(monkeypatch, tmp_path, extra_error="ERROR: [Bandcamp] x: something new", script=SILENT_OUTPUT)
    assert (error.value.code, error.value.unexplained) == ("failed", False)


async def test_bandcamp_albums_with_nothing_to_play_are_unavailable(monkeypatch, tmp_path):
    from scdlbot.ytdlp import DownloadError

    output = r"""
print("[Bandcamp:album] Extracting URL: https://a.bandcamp.com/album/b")
print("[download] Downloading playlist: B")
print("[Bandcamp:album] Playlist B: Downloading 0 items")
print("[download] Finished downloading playlist: B")
"""
    with pytest.raises(DownloadError) as error:
        await run_fake_ytdlp(monkeypatch, tmp_path, script=output, url="https://a.bandcamp.com/album/b")
    assert (error.value.code, error.value.unexplained) == ("unavailable", False)
    with pytest.raises(DownloadError) as error:  # on other sites it may be something else, e.g. a login
        await run_fake_ytdlp(monkeypatch, tmp_path, script=output.replace("[Bandcamp:album]", "[instagram:story]"))
    assert (error.value.code, error.value.unexplained) == ("failed", True)


def test_to_item_authors_per_site():
    x = to_item({"filepath": "/a.mp4", "uploader": "NASA", "uploader_id": "NASA"}, "video", "Twitter")
    assert (x.author_name, x.author_handle, x.author_url) == ("NASA", "NASA", "https://twitter.com/NASA")
    tiktok = to_item({"filepath": "/a.mp4", "uploader": "leenabhushan", "channel": "Leena"}, "video", "TikTok")
    assert (tiktok.author_name, tiktok.author_handle, tiktok.author_url) == ("Leena", "leenabhushan", "https://www.tiktok.com/@leenabhushan")
    other = to_item({"filepath": "/a.mp4", "uploader": "Someone"}, "video", "vimeo.com")
    assert (other.author_name, other.author_handle, other.author_url) == ("Someone", None, None)


def test_to_item_source_urls():
    info = {
        "filepath": "/a.mp4", "uploader": "cooper5087", "channel": "Cooper",
        "webpage_url": "https://www.tiktok.com/@/video/7597891508473482499?_r=1&u_code=f1c9b84ahfdihl",
    }  # fmt: skip
    assert to_item(info, "video", "TikTok").source_url == "https://www.tiktok.com/@cooper5087/video/7597891508473482499"
    track = {"filepath": "/a.m4a", "webpage_url": "https://soundcloud.com/a/t1", "playlist_webpage_url": "https://soundcloud.com/a/sets/s"}
    assert (to_item(track, "audio", "SoundCloud").source_url, to_item(track, "audio", "SoundCloud").playlist_url) == (track["webpage_url"], track["playlist_webpage_url"])
    assert to_item({"filepath": "/a.m4a"}, "audio", "SoundCloud").source_url is None


def test_build_command_video_height():
    long = build_command("https://youtu.be/x", "video", Path("/tmp/job"), Config(), [], height=480)
    assert long[long.index("-S") + 1] == "vcodec:h264,res:480,acodec:aac,ext:mp4:m4a"
    short = build_command("https://www.tiktok.com/@u/video/1", "video", Path("/tmp/job"), Config(), [])
    assert short[short.index("-S") + 1] == "vcodec:h264,res:720,acodec:aac,ext:mp4:m4a"


def test_build_command_always_mp3():
    command = build_command("https://youtu.be/x", "audio", Path("/tmp/job"), Config(), [], mp3=True)
    assert command[command.index("--audio-format") + 1] == "mp3" and command[command.index("--audio-quality") + 1] == "2"
    assert build_command("https://youtu.be/x", "audio", Path("/tmp/job"), Config(), [])[13:] != command[13:]


def test_logged_command_leaves_out_proxy_passwords():
    command = build_command("https://youtu.be/x", "audio", Path("/tmp/job"), Config(), ["--proxy", "http://user:secret@10.0.0.1:3128"])
    line = command_for_logs(command)
    assert "--proxy http://10.0.0.1:3128" in line and "secret" not in line
    assert command_for_logs(["yt-dlp", "--proxy", "socks5://u:p@[2a01::1]:1080", "u"]) == "yt-dlp --proxy 'socks5://[2a01::1]:1080' u"


async def test_downloaded_cookies_are_only_for_the_bot(tmp_path):
    import stat

    import httpx

    from scdlbot.ytdlp import Cookies

    cookies = Cookies("firefox:" + str(tmp_path / "firefox" / "profile") + ":http://cookies.test/cookies.sqlite", tmp_path / "unused")
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b"SQLite format 3\0"))
    async with httpx.AsyncClient(transport=transport) as client:
        await cookies.refresh(client)
    assert cookies.file.read_bytes() == b"SQLite format 3\0"
    assert stat.S_IMODE(cookies.file.stat().st_mode) == 0o600 and stat.S_IMODE(cookies.file.parent.stat().st_mode) == 0o700
    assert cookies.args(tmp_path) == ["--cookies-from-browser", f"firefox:{tmp_path / 'firefox' / 'profile'}"]


async def test_bot_check_with_invalid_cookies_means_logged_out(monkeypatch, tmp_path):
    from scdlbot.ytdlp import DownloadError

    bot_check = "ERROR: [youtube] x: Sign in to confirm you’re not a bot. Use --cookies-from-browser or --cookies for the authentication"
    warning = "WARNING: [youtube] The provided YouTube account cookies are no longer valid. They have likely been rotated in the browser as a security measure."
    for error, script in (("logged_out", f"import sys\nprint({warning!r}, file=sys.stderr)\n"), ("blocked", "import sys\n")):
        with pytest.raises(DownloadError) as caught:
            await run_fake_ytdlp(monkeypatch, tmp_path, extra_error=bot_check, script=script, url="https://youtu.be/x")
        assert caught.value.code == error


async def test_refresh_tells_if_the_cookies_changed(tmp_path):
    import httpx

    from scdlbot.ytdlp import Cookies

    cookies, content = Cookies("http://cookies.test/cookies.txt", tmp_path / "cookies.txt"), b"one"
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=content))) as client:
        assert await cookies.refresh(client) and not await cookies.refresh(client)
        content = b"two"
        assert await cookies.refresh(client)
