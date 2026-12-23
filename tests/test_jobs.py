import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from scdlbot import jobs as jobs_module
from scdlbot.config import Config
from scdlbot.db import DB, Job
from scdlbot.jobs import JobQueue
from scdlbot.routes import RoutePool, from_env
from scdlbot.ytdlp import DownloadError


class FakeBot:
    username, id = "scdlbot", 1

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        async def method(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return SimpleNamespace(message_id=99)  # like a sent Message

        return method

    def names(self):
        return [name for name, _, _ in self.calls]


def fake_download(count: int, error: str | None = None, delay: float = 0, playlist_count: int | None = None):
    async def download(url, kind, job_dir: Path, cfg, extra=(), photos=False, mp3=False, **options):
        for n in range(count):
            await asyncio.sleep(delay)
            path = job_dir / f"{n}.m4a"
            path.write_bytes(b"x" * 100)
            info = {"filepath": str(path), "title": f"Artist - Track {n}", "duration": 60}
            if count > 1 or playlist_count:
                info |= {"playlist_index": n + 1, "playlist_count": playlist_count or count}
            yield info
        if error:
            raise DownloadError(error)

    return download


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    cfg = Config(dl_dir=tmp_path / "dl", max_playlist_items=12, job_timeout=5, workers=2, max_user_jobs=2)
    db = await DB.open(":memory:")
    bot = FakeBot()
    queue = JobQueue(cfg, db, bot, RoutePool(*from_env(cfg)))

    async def run(download, **job_fields) -> Job:
        monkeypatch.setattr(jobs_module, "download", download)
        values = {
            "chat_id": 5,
            "chat_type": "private",
            "user_id": 7,
            "message_id": 10,
            "url": "https://youtu.be/x",
            "site": "YouTube",
            "kind": "audio",
            "captions": True,
            "wait_message_id": 11,
        }
        job = await db.add_job(Job(status="queued", **(values | job_fields)))
        await queue._run(job)
        return job

    yield cfg, db, bot, queue, run
    await db.close()


async def test_single_track(setup):
    cfg, db, bot, queue, run = setup
    job = await run(fake_download(1))
    assert (job.status, job.items, job.error) == ("done", 1, None)
    assert bot.names() == ["send_audio", "delete_message"]
    _, _, kwargs = bot.calls[0]
    assert (kwargs["performer"], kwargs["title"]) == ("Artist", "Track 0")
    assert "got it from" in kwargs["caption"]
    assert not (cfg.dl_dir / str(job.id)).exists()  # job dir cleaned up


async def test_album_in_groups_of_ten_and_cap_message(setup):
    cfg, db, bot, queue, run = setup
    job = await run(fake_download(12, playlist_count=40))
    assert (job.status, job.items) == ("done", 12)
    assert bot.names() == ["send_media_group", "send_media_group", "send_message", "delete_message"]
    assert len(bot.calls[0][1][1]) == 10 and len(bot.calls[1][1][1]) == 2
    assert "12 of 40" in bot.calls[2][1][1]


async def test_partial_and_failed(setup):
    cfg, db, bot, queue, run = setup
    job = await run(fake_download(1, error="unavailable"))
    assert (job.status, job.error) == ("partial", "unavailable")
    job = await run(fake_download(0, error="region"))
    assert (job.status, job.error, job.items) == ("failed", "region", 0)
    assert "my country" in bot.calls[-2][1][1]


async def test_timeout_keeps_what_was_sent(setup):
    cfg, db, bot, queue, run = setup
    job = await run(fake_download(10, delay=0.6, playlist_count=10), url="https://youtu.be/slow")
    assert job.status == "partial" and job.error == "timeout" and 5 <= job.items <= 9


async def test_limits(setup):
    cfg, db, bot, queue, run = setup
    assert queue.room_for(7, 5) == (2, "user")
    queue.put(Job(5, "private", 7, 1, "u", "s", "audio", True, "queued"))
    queue.put(Job(5, "private", 7, 2, "u", "s", "audio", True, "queued"))
    assert queue.room_for(7, 1) == (0, "user")
    assert queue.room_for(8, 1) == (1, None)


async def test_youtube_has_its_own_pool(setup):
    cfg, db, bot, queue, run = setup
    queue.put(Job(5, "private", 7, 1, "https://youtu.be/x", "YouTube", "audio", True, "queued"))
    queue.put(Job(5, "private", 8, 2, "https://soundcloud.com/a/b", "SoundCloud", "audio", True, "queued"))
    assert (queue.queues["youtube"].qsize(), queue.queues["main"].qsize(), queue.size()) == (1, 1, 2)
    queue.busy["youtube"] = queue.pools["youtube"]  # all YouTube workers busy: new YouTube links wait, others don't
    assert queue.waiting("YouTube") == 2 and queue.waiting("SoundCloud") == 0


def fake_instagram_post(kinds: str):
    """kinds like "pvp": photo, video, photo; one entry each, as yt-dlp.download yields them."""

    async def download(url, kind, job_dir: Path, cfg, extra=(), photos=False, mp3=False, **options):
        assert photos  # Instagram asks for photos
        for n, k in enumerate(kinds, start=1):
            path = job_dir / f"{n:03d}.{'jpg' if k == 'p' else 'mp4'}"
            path.write_bytes(b"x" * 100)
            info = {"filepath": str(path), "channel": "gpchelkin", "uploader": "George Pchelkin", "description": "Апшеронская <узкоколейка>"}
            if len(kinds) > 1:
                info |= {"playlist_index": n, "playlist_count": len(kinds)}
            if k == "p":
                info["_photo"] = True
            else:
                info |= {"vcodec": "avc1.4d401f", "width": 720, "height": 720}
            yield info

    return download


async def test_instagram_carousel_goes_out_as_one_album_with_author(setup):
    cfg, db, bot, queue, run = setup
    job = await run(fake_instagram_post("ppvp"), url="https://www.instagram.com/gpchelkin/p/B5P4ApFHE6_/?igsh=MWQ1ZGUx", site="Instagram", kind="video")
    assert (job.status, job.items) == ("done", 4)
    name, args, kwargs = bot.calls[0]
    assert name == "send_media_group"
    media = args[1]
    assert [type(m).__name__ for m in media] == ["InputMediaPhoto", "InputMediaPhoto", "InputMediaVideo", "InputMediaPhoto"]
    caption = media[0].caption
    assert 'Author: <b>George Pchelkin</b> (<a href="https://www.instagram.com/gpchelkin/">@gpchelkin</a>)' in caption
    assert "<blockquote expandable>Апшеронская &lt;узкоколейка&gt;</blockquote>" in caption
    # Every file starts with the invisible source link, without the sharer's tracking; the rest only on the first:
    hidden = '<a href="https://www.instagram.com/gpchelkin/p/B5P4ApFHE6_/">\u200b\u200b</a>'
    assert caption.startswith(hidden + "@scdlbot <i>got it from</i>")
    assert all(m.caption == hidden for m in media[1:])


async def test_instagram_single_photo(setup):
    cfg, db, bot, queue, run = setup
    job = await run(fake_instagram_post("p"), url="https://www.instagram.com/p/B2DWUSAn9E9/", site="Instagram", kind="video")
    assert job.status == "done"
    assert bot.names()[0] == "send_photo"
    assert "@gpchelkin" in bot.calls[0][2]["caption"]


async def test_source_links_follow_settings(tmp_path):
    from scdlbot.media import Item
    from scdlbot.sender import Sender

    url = "https://youtu.be/jNQXAC9IVRw?si=AbC"
    item = Item(tmp_path / "a.m4a", "audio", source_url="https://www.youtube.com/watch?v=jNQXAC9IVRw")
    no_captions = Job(5, "private", 7, 10, url, "YouTube", "audio", False, "running", id=1)
    caption = Sender(FakeBot(), Config(), no_captions)._caption(item)
    assert caption == '<a href="https://www.youtube.com/watch?v=jNQXAC9IVRw">\u200b\u200b</a>'
    assert Sender(FakeBot(), Config(hidden_source_links=False), no_captions)._caption(item) is None
    with_captions = Job(5, "private", 7, 10, url, "YouTube", "audio", True, "running", id=1)
    caption = Sender(FakeBot(), Config(normalize_urls=False, hidden_source_links=False), with_captions)._caption(item)
    assert caption == f'@scdlbot <i>got it from</i> <a href="{url}">YouTube</a>'


async def test_short_behind_a_youtu_be_link_goes_out_as_video(setup):
    cfg, db, bot, queue, run = setup
    kinds = []

    async def download(url, kind, job_dir: Path, cfg, extra=(), photos=False, mp3=False, **options):
        kinds.append(kind)
        path = job_dir / ("short.mp4" if kind == "video" else "short.m4a")
        path.write_bytes(b"x" * 100)
        yield {"filepath": str(path), "title": "Short", "duration": 20, "media_type": "short", "vcodec": "avc1.4D401F"}

    job = await run(download)  # https://youtu.be/x, audio
    assert (job.status, job.kind, kinds) == ("done", "video", ["audio", "video"])
    assert bot.names() == ["send_video", "delete_message"]


def test_author_line():
    from scdlbot.media import Item
    from scdlbot.sender import author_line

    def line(**kw):
        return author_line(Item(Path("/a"), "video", **kw))

    assert line(author_name="NASA", author_handle="nasa", author_url="https://x.com/nasa") == 'Author: <a href="https://x.com/nasa">@nasa</a>'
    assert line(author_handle="a_b") == "Author: <code>@a_b</code>"
    assert line(author_name="Tom & Jerry") == "Author: <b>Tom &amp; Jerry</b>"
    assert line() is None


async def test_twitter_photos_and_text_via_embed_endpoint(tmp_path):
    from contextlib import nullcontext

    import httpx

    from tests.test_twitter import PHOTO_TWEET, client_for

    text_only = PHOTO_TWEET | {"text": "just words", "display_text_range": [0, 10], "mediaDetails": []}
    cfg = Config(dl_dir=tmp_path / "dl")
    db = await DB.open(":memory:")
    bot = FakeBot()
    async with client_for({"111": PHOTO_TWEET, "222": text_only}) as http:
        queue = JobQueue(cfg, db, bot, RoutePool(*from_env(cfg)), http_client=lambda route: nullcontext(http))
        for twid in ("111", "222"):
            job = await db.add_job(Job(5, "private", 7, 10, f"https://x.com/u/status/{twid}", "Twitter", "video", True, "queued"))
            await queue._run(job)
            assert job.status == "done"
    album, text = bot.calls[0], bot.calls[1]
    assert album[0] == "send_media_group" and [type(m).__name__ for m in album[1][1]] == ["InputMediaPhoto", "InputMediaPhoto"]
    assert "got it from</i> <a" in album[1][1][0].caption and ">Twitter</a>" in album[1][1][0].caption
    assert text[0] == "send_message" and "just words" in text[1][1] and "@hairball1952" in text[1][1]
    await db.close()
    assert isinstance(http, httpx.AsyncClient)


def two_routes(queue: JobQueue) -> None:
    from scdlbot.routes import Route

    queue.routes.update([Route("fin1", source_address="0.0.0.0"), Route("fra1", proxy="http://127.0.0.1:3187")], {})


def blocked_through(route_arg: str, then_items: int = 1):
    """A download that the site blocks when it goes through the given route (seen in yt-dlp's arguments)."""
    calls = []

    async def download(url, kind, job_dir: Path, cfg, extra=(), photos=False, mp3=False, **options):
        calls.append(list(extra))
        if route_arg in extra:
            raise DownloadError("blocked", "ERROR: [soundcloud] x: HTTP Error 403: Forbidden")
        async for info in fake_download(then_items)(url, kind, job_dir, cfg, extra):
            yield info

    download.calls = calls
    return download


async def test_blocked_download_is_tried_again_through_another_route(setup):
    cfg, db, bot, queue, run = setup
    two_routes(queue)
    queue.routes.turns["SoundCloud"] = 1  # fra1 is next
    download = blocked_through("http://127.0.0.1:3187")
    job = await run(download, site="SoundCloud", url="https://soundcloud.com/a/b")
    assert (job.status, job.route) == ("done", "fin1")
    assert [call[:2] for call in download.calls] == [["--proxy", "http://127.0.0.1:3187"], ["--source-address", "0.0.0.0"]]
    (row,) = await db._all("SELECT route FROM jobs WHERE id = ?", (job.id,))
    assert row[0] == "fin1"
    results = {(route, code) for _, _, route, code in queue.routes.attempts}
    assert results == {("fra1", "blocked"), ("fin1", None)}  # both tries count for the routes' health


async def test_unexplained_failure_is_tried_again_through_another_route(setup):
    cfg, db, bot, queue, run = setup
    two_routes(queue)
    queue.routes.turns["SoundCloud"] = 1  # fra1 is next
    calls = []

    async def download(url, kind, job_dir: Path, cfg, extra=(), photos=False, mp3=False, **options):
        calls.append(extra[0])
        if "--proxy" in extra:
            raise DownloadError("failed", "yt-dlp exited with 1 and no error line, last: [soundcloud] b: Downloading webpage", unexplained=True)
        async for info in fake_download(1)(url, kind, job_dir, cfg, extra):
            yield info

    job = await run(download, site="SoundCloud", url="https://soundcloud.com/a/b")
    assert (job.status, job.route, calls) == ("done", "fin1", ["--proxy", "--source-address"])
    job = await run(fake_download(0, error="failed"), site="SoundCloud", url="https://soundcloud.com/a/b")
    assert (job.status, job.error) == ("failed", "failed")  # an ERROR line yt-dlp gave: not tried again


async def test_other_errors_and_partly_sent_jobs_are_not_tried_again(setup):
    cfg, db, bot, queue, run = setup
    two_routes(queue)
    job = await run(fake_download(0, error="unavailable"), site="SoundCloud", url="https://soundcloud.com/a/b")
    assert (job.status, job.error) == ("failed", "unavailable")
    job = await run(fake_download(2, error="blocked"), site="SoundCloud", url="https://soundcloud.com/a/sets/s")
    assert (job.status, job.error) == ("partial", "blocked")  # 2 tracks went out already: no second try


def with_login_route(queue: JobQueue, cookies_file: Path) -> None:
    """An Instagram account on fin1, for the downloads that need a login."""
    from scdlbot.routes import Account, Route
    from scdlbot.ytdlp import Cookies

    cookies_file.write_text("# Netscape HTTP Cookie File\n")
    account = Account("fin1-login", "fin1", Cookies(str(cookies_file), cookies_file), when_needed=("Instagram",))
    routes = [Route("fin1", source_address="0.0.0.0"), Route("fra1", proxy="http://127.0.0.1:3187")]
    queue.routes.update(routes, {"default": ["fin1", "fra1"]}, [account])


def needs_login():
    """A download the site blocks through the proxy, and gives only to logged-in users (with --cookies)."""
    calls = []

    async def download(url, kind, job_dir: Path, cfg, extra=(), photos=False, mp3=False, **options):
        calls.append("login" if "--cookies" in extra else "fra1" if "--proxy" in extra else "fin1")
        if "--proxy" in extra:
            raise DownloadError("blocked", "ERROR: [Instagram] x: HTTP Error 429: Too Many Requests")
        if "--cookies" not in extra:
            raise DownloadError("restricted", "ERROR: [Instagram] x: It can't be seen by certain audiences.")
        async for info in fake_download(1)(url, kind, job_dir, cfg, extra):
            yield info

    download.calls = calls
    return download


async def test_downloads_for_logged_in_users_go_through_the_login_route(setup):
    cfg, db, bot, queue, run = setup
    with_login_route(queue, cfg.dl_dir.parent / "instagram-cookies.txt")
    queue.routes.turns["Instagram"] = 1  # fra1 is next: blocked, then fin1: restricted, then the login route
    download = needs_login()
    job = await run(download, site="Instagram", url="https://www.instagram.com/reel/x/", kind="video")
    assert (job.status, job.route, download.calls) == ("done", "fin1-login", ["fra1", "fin1", "login"])
    assert {(route, code) for _, _, route, code in queue.routes.attempts} == {("fra1", "blocked"), ("fin1", "restricted"), ("fin1-login", None)}


async def test_sites_without_login_routes_are_not_tried_again(setup):
    cfg, db, bot, queue, run = setup
    with_login_route(queue, cfg.dl_dir.parent / "instagram-cookies.txt")
    queue.routes.turns["TikTok"] = 0  # fin1: restricted, and TikTok has no login route
    job = await run(needs_login(), site="TikTok", url="https://www.tiktok.com/@u/video/1", kind="video")
    assert (job.status, job.error, job.route) == ("failed", "restricted", "fin1")


async def test_an_account_logs_in_to_a_when_needed_site_only_when_needed(setup):
    """A browser profile on fra1: always for YouTube, only when needed for TikTok, whose downloads through fra1 are anonymous."""
    from scdlbot.routes import Account, Route
    from scdlbot.ytdlp import Cookies

    cfg, db, bot, queue, run = setup
    profile = cfg.dl_dir.parent / "profile-cookies.txt"
    profile.write_text("# Netscape HTTP Cookie File\n")
    account = Account("firefox", "fra1", Cookies(str(profile), profile), always=("YouTube",), when_needed=("TikTok",))
    routes = [Route("fin1", source_address="0.0.0.0"), Route("fra1", proxy="http://127.0.0.1:3187")]
    queue.routes.update(routes, {"default": ["fin1", "fra1"]}, [account])
    queue.routes.turns["TikTok"] = 1  # fra1 is next
    calls = []

    async def download(url, kind, job_dir: Path, cfg, extra=(), photos=False, mp3=False, **options):
        calls.append("with cookies" if "--cookies" in extra else "without")
        if "--cookies" not in extra:
            raise DownloadError("login", "ERROR: [TikTok] 1: This post may not be comfortable for some audiences. Log in for access.")
        async for info in fake_download(1)(url, kind, job_dir, cfg, extra):
            yield info

    job = await run(download, site="TikTok", url="https://www.tiktok.com/@u/video/1", kind="video")
    assert (job.status, job.route, calls) == ("done", "firefox", ["without", "with cookies"])


async def test_stories_go_straight_to_the_login_route(setup):
    cfg, db, bot, queue, run = setup
    with_login_route(queue, cfg.dl_dir.parent / "instagram-cookies.txt")
    download = needs_login()
    job = await run(download, site="Instagram", url="https://www.instagram.com/stories/moda_center/4019824129981216758", kind="video")
    assert (job.status, job.route, download.calls) == ("done", "fin1-login", ["login"])  # no anonymous try first


def formats_only_without_cookies():
    """YouTube with the account's cookies offers only DRM formats of the video; without them, the video."""
    calls = []

    async def download(url, kind, job_dir: Path, cfg, extra=(), photos=False, mp3=False, **options):
        calls.append("cookies" if "--cookies" in extra else "anonymous")
        if "--cookies" in extra:
            raise DownloadError("formats", "ERROR: [youtube] x: Requested format is not available.")
        async for info in fake_download(1)(url, kind, job_dir, cfg, extra):
            yield info

    download.calls = calls
    return download


async def test_downloads_the_account_gets_no_formats_for_are_tried_again_without_cookies(setup):
    from scdlbot.routes import Account, Route
    from scdlbot.ytdlp import Cookies

    cfg, db, bot, queue, run = setup
    cookies = cfg.dl_dir.parent / "youtube-cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    account = Account("youtube", "fra1", Cookies(str(cookies), cookies), always=("YouTube",))
    queue.routes.update([Route("fra1", proxy="http://127.0.0.1:3187")], {}, [account])
    download = formats_only_without_cookies()
    job = await run(download, kind="video")
    assert (job.status, job.route, download.calls) == ("done", "fra1", ["cookies", "anonymous"])

    two_routes(queue)  # no cookies: nothing else to try
    job = await run(fake_download(0, error="formats"))
    assert (job.status, job.error) == ("failed", "formats")
    assert "any format" in bot.calls[-2][1][1]  # the reply before deleting "wait a bit"


async def test_stories_without_login_routes_still_go_anonymous(setup):
    cfg, db, bot, queue, run = setup
    two_routes(queue)
    job = await run(needs_login(), site="Instagram", url="https://www.instagram.com/stories/moda_center/1", kind="video")
    assert (job.status, job.error, job.route) == ("failed", "restricted", "fin1")


def recording_download(vcodec: str = "avc1.4D401F"):
    """A one-video download that remembers the kind and height it was asked for."""
    asked = []

    async def download(url, kind, job_dir: Path, cfg, extra=(), photos=False, mp3=False, **options):
        asked.append((kind, options.get("height")))
        path = job_dir / "v.mp4"
        path.write_bytes(b"x" * 100)
        yield {"filepath": str(path), "title": "Clip", "duration": 60, "vcodec": vcodec, "width": 854, "height": 480}

    download.asked = asked
    return download


async def test_videos_of_audio_sites_are_480p_and_short_videos_720p(setup):
    cfg, db, bot, queue, run = setup
    download = recording_download()
    await run(download, kind="video", url="https://www.youtube.com/watch?v=jNQXAC9IVRw")
    await run(download, kind="video", site="TikTok", url="https://www.tiktok.com/@u/video/1")
    assert download.asked == [("video", 480), ("video", 720)]
    assert [name for name in bot.names() if name.startswith("send_")] == ["send_video", "send_video"]


async def test_video_of_an_audio_only_site_goes_out_as_audio(setup):
    cfg, db, bot, queue, run = setup
    job = await run(recording_download(vcodec="none"), kind="video", site="mixcloud.com", url="https://www.mixcloud.com/dj/set/")
    assert job.status == "done" and bot.names()[0] == "send_audio"


def muted_through(*silent_routes: str):
    """A video that comes without sound through these routes (seen in yt-dlp's arguments), and with it through the others."""
    calls = []

    async def download(url, kind, job_dir: Path, cfg, extra=(), photos=False, mp3=False, **options):
        route = "fra1" if "--proxy" in extra else "fin1"
        calls.append(route)
        path = job_dir / f"reel.{'silent' if route in silent_routes else 'sound'}.mp4"
        path.write_bytes(b"x" * 100)
        yield {"filepath": str(path), "title": "Reel", "vcodec": "avc1", "acodec": "none" if route in silent_routes else "mp4a.40.5"}

    download.calls = calls
    return download


@pytest.fixture
def ffprobe_sound(monkeypatch):
    async def has_audio(path: Path) -> bool:
        return "silent" not in path.name

    monkeypatch.setattr(jobs_module, "has_audio", has_audio)


async def test_video_without_sound_is_tried_through_another_route(setup, ffprobe_sound):
    cfg, db, bot, queue, run = setup
    two_routes(queue)
    queue.routes.turns["Instagram"] = 0  # fin1 first: Instagram muted the reel's music there
    download = muted_through("fin1")
    job = await run(download, site="Instagram", url="https://www.instagram.com/reel/x/", kind="video")
    assert (job.status, job.route, download.calls) == ("done", "fra1", ["fin1", "fra1"])
    assert "without sound" not in bot.calls[0][2]["caption"]


async def test_video_without_sound_through_every_route_goes_out_with_a_note(setup, ffprobe_sound, monkeypatch):
    cfg, db, bot, queue, run = setup
    two_routes(queue)
    download = muted_through("fin1", "fra1")
    job = await run(download, site="Instagram", url="https://www.instagram.com/reel/x/", kind="video")
    assert (job.status, len(download.calls)) == ("done", 2)  # the last route's video goes out, no third download
    assert "🔇 Sorry, Instagram gave me this video without sound." in bot.calls[0][2]["caption"]

    async def no_tweet(url, client):
        return None  # not from Twitter's embed endpoint: a video tweet goes to yt-dlp

    monkeypatch.setattr(jobs_module.twitter, "fetch", no_tweet)
    download = muted_through("fin1", "fra1")  # Twitter GIFs have no sound by design: no retry, no note
    job = await run(download, site="Twitter", url="https://twitter.com/u/status/1", kind="video")
    assert (job.status, len(download.calls)) == ("done", 1)
    assert "without sound" not in bot.calls[-2][2]["caption"]


async def test_the_owner_gets_the_error_of_their_own_links_in_private(setup):
    cfg, db, bot, queue, run = setup
    queue.cfg = cfg = Config(**(vars(cfg) | {"owner_id": 7}))
    two_routes(queue)
    queue.routes.turns["SoundCloud"] = 1  # fra1 first, then fin1
    download = blocked_through("http://127.0.0.1:3187")
    await run(download, site="SoundCloud", url="https://soundcloud.com/a/b")  # the second try worked: nothing for the owner
    assert "send_message" not in bot.names()

    async def blocked_everywhere(url, kind, job_dir: Path, cfg, extra=(), photos=False, mp3=False, **options):
        raise DownloadError("blocked", "ERROR: [soundcloud] x: HTTP Error 403: <Forbidden>")
        yield

    bot.calls.clear()
    job = await run(blocked_everywhere, site="SoundCloud", url="https://soundcloud.com/a/c", chat_id=-100, chat_type="supergroup")
    assert bot.names() == ["send_message", "delete_message", "send_message"]  # the usual reply in the chat, then the owner's
    (chat_id, text), kwargs = bot.calls[2][1], bot.calls[2][2]
    assert chat_id == 7 and kwargs["parse_mode"] == "HTML"
    assert f"<b>SoundCloud</b>: your download failed (blocked), job {job.id}\nhttps://soundcloud.com/a/c" in text
    assert "<code>fra1 (proxy http://127.0.0.1:3187): blocked: ERROR: [soundcloud] x: HTTP Error 403: &lt;Forbidden&gt;</code>" in text
    assert "<code>fin1 (direct, from 0.0.0.0): blocked:" in text

    bot.calls.clear()
    await run(blocked_everywhere, site="SoundCloud", url="https://soundcloud.com/a/d", user_id=8)  # someone else's link
    assert bot.names() == ["send_message", "delete_message"]


async def test_the_owner_gets_the_errors_of_groups_and_channels_they_are_in(setup):
    cfg, db, bot, queue, run = setup
    queue.cfg = Config(**(vars(cfg) | {"owner_id": 7}))
    lookups = []

    async def get_chat_member(chat_id, user_id):
        lookups.append((chat_id, user_id))
        if chat_id == -1003 and user_id == 7:
            raise jobs_module.TelegramError("Bad Request: member list is inaccessible")  # a channel where the bot isn't an admin
        status = "left" if chat_id == -1002 and user_id == 7 else "member"
        return SimpleNamespace(status=status, user=SimpleNamespace(full_name="Friend <3"))

    async def get_chat(chat_id):
        return SimpleNamespace(title="Music & friends")

    bot.get_chat_member, bot.get_chat = get_chat_member, get_chat
    failing = fake_download(0, error="unavailable")
    links = {"site": "SoundCloud", "url": "https://soundcloud.com/a/b", "user_id": 8, "chat_type": "supergroup"}

    job = await run(failing, chat_id=-1001234, **links)
    assert bot.names() == ["send_message", "delete_message", "send_message"]
    (chat_id, text) = bot.calls[2][1]
    assert chat_id == 7
    assert text.startswith(
        '⚠️ <b>SoundCloud</b>: a download from <a href="tg://user?id=8">Friend &lt;3</a> in '
        f'<a href="https://t.me/c/1234/10">Music &amp; friends</a> failed (unavailable), job {job.id}\nhttps://soundcloud.com/a/b'
    )

    bot.calls.clear()
    await run(failing, chat_id=-1001234, **links | {"user_id": None, "chat_type": "channel"})  # a channel post
    assert "a download in <a href" in bot.calls[2][1][1]
    assert lookups.count((-1001234, 7)) == 1  # whether the owner is in the chat is remembered

    for chat_id in (-1002, -1003, 5):  # the owner left the group; the bot can't tell; someone's private chat
        bot.calls.clear()
        await run(failing, chat_id=chat_id, **links | {"chat_type": "private" if chat_id == 5 else "supergroup"})
        assert bot.names() == ["send_message", "delete_message"]


# Files already on Telegram

VIDEO_URL = "https://youtu.be/jNQXAC9IVRw?si=AbC"


class TelegramWithFiles(FakeBot):
    """Gives every sent file an ID, and takes the IDs back, except those in refused: {ID: error}."""

    def __init__(self):
        super().__init__()
        self.refused = {}

    def __getattr__(self, name):
        if name not in ("send_audio", "send_video"):
            return super().__getattr__(name)

        async def send(chat_id, file, **kwargs):
            self.calls.append((name, (chat_id, file), kwargs))
            if isinstance(file, str) and file in self.refused:
                raise self.refused[file]
            return SimpleNamespace(message_id=99, **{name.removeprefix("send_"): SimpleNamespace(file_id=f"ID{len(self.calls)}")})

        return send


@pytest.fixture
def telegram(setup):
    queue = setup[3]
    queue.bot = TelegramWithFiles()
    return queue.bot


def counted(download):
    async def counting(*args, **kwargs):
        counting.calls += 1
        async for info in download(*args, **kwargs):
            yield info

    counting.calls = 0
    return counting


async def test_a_link_sent_again_gets_the_file_already_on_telegram(setup, telegram):
    cfg, db, bot, queue, run = setup
    download = counted(fake_download(1))
    first = await run(download, url=VIDEO_URL)
    again = await run(download, url="https://www.youtube.com/watch?v=jNQXAC9IVRw&t=5", chat_id=6, message_id=20)
    assert download.calls == 1
    assert (first.status, again.status, again.items, again.route, again.bytes) == ("done", "done", 1, "reused", 0)
    name, (chat_id, file), kwargs = telegram.calls[2]
    assert (name, chat_id, file) == ("send_audio", 6, "ID1")
    assert "got it from" in kwargs["caption"] and kwargs["reply_parameters"].message_id == 20
    assert telegram.names() == ["send_audio", "delete_message"] * 2
    assert len(queue.routes.attempts) == 1  # says nothing about the routes
    await run(download, url=VIDEO_URL, kind="video")
    await run(download, url=VIDEO_URL, mp3=True)
    assert download.calls == 3  # other settings, other files


async def test_what_is_not_saved(setup, telegram):
    cfg, db, bot, queue, run = setup
    await run(fake_download(2), site="SoundCloud", url="https://soundcloud.com/a/sets/b")
    await run(fake_download(1, playlist_count=1), site="SoundCloud", url="https://soundcloud.com/a/likes")  # a list of one, for now
    await run(fake_download(1, error="unavailable"), url=VIDEO_URL)  # partial
    await run(fake_download(1), site="Bandcamp", url="https://a.bandcamp.com/track/b")
    assert await db._all("SELECT key FROM files") == []
    cfg_off = Config(dl_dir=cfg.dl_dir, reuse_files_days=0)
    queue.cfg = cfg_off
    await run(fake_download(1), url=VIDEO_URL)
    assert await db._all("SELECT key FROM files") == []


async def test_a_file_telegram_doesnt_take_any_more_is_downloaded(setup, telegram):
    from telegram.error import BadRequest, Forbidden

    cfg, db, bot, queue, run = setup
    download = counted(fake_download(1))
    await run(download, url=VIDEO_URL)
    telegram.refused["ID1"] = BadRequest("Wrong remote file identifier specified: can't unserialize it")
    job = await run(download, url=VIDEO_URL)
    assert (job.status, job.items, download.calls) == ("done", 1, 2) and job.route != "reused"
    ((file_id,),) = await db._all("SELECT file_id FROM files")
    assert file_id not in ("ID1", None)
    telegram.refused[file_id] = BadRequest("Not enough rights to send audios to the chat")
    job = await run(download, url=VIDEO_URL)  # the chat's fault, not the file's
    assert (job.status, job.error, download.calls) == ("failed", "send", 2)
    telegram.refused[file_id] = Forbidden("bot was blocked by the user")
    job = await run(download, url=VIDEO_URL)
    assert (job.status, job.error, download.calls) == ("cancelled", "forbidden", 2)


async def test_jobs_with_a_saved_file_dont_wait_behind_downloads(setup, telegram):
    from telegram.error import BadRequest

    cfg, db, bot, queue, run = setup
    await run(fake_download(1), url=VIDEO_URL)

    async def submit(url: str) -> Job:
        job = await db.add_job(Job(5, "private", 7, 10, url, "YouTube", "audio", True, "queued"))
        await queue.submit(job)
        return job

    await submit(VIDEO_URL)
    await submit("https://youtu.be/aaaaaaaaaaa")
    assert (queue.queues["main"].qsize(), queue.queues["youtube"].qsize()) == (1, 1)
    telegram.refused["ID1"] = BadRequest("Wrong file identifier")
    job = queue.queues["main"].get_nowait()
    await queue._run(job)  # it has to be downloaded after all: in YouTube's own pool
    assert (queue.queues["main"].qsize(), queue.queues["youtube"].qsize(), job.status) == (0, 2, "queued")
    assert not queue.quick


async def test_a_saved_short_goes_out_as_video(setup, telegram):
    cfg, db, bot, queue, run = setup

    async def download(url, kind, job_dir: Path, cfg, extra=(), photos=False, mp3=False, **options):
        path = job_dir / f"short.{kind}"
        path.write_bytes(b"x" * 100)
        yield {"filepath": str(path), "title": "Short", "duration": 20, "media_type": "short", "vcodec": "avc1", "acodec": "mp4a", "width": 1, "height": 2}

    await run(download, url=VIDEO_URL)
    job = await run(fake_download(0, error="failed"), url=VIDEO_URL)
    assert (job.status, job.kind, job.kinds) == ("done", "video", '{"short": 1}')


# Albums, stalled servers and limited accounts


async def test_audio_goes_in_its_own_album(setup):
    """A TikTok user's page: videos, and posts that only have sound. Telegram refuses them in one album."""
    cfg, db, bot, queue, run = setup

    async def download(url, kind, job_dir: Path, cfg, extra=(), photos=False, mp3=False, **options):
        for n, vcodec in enumerate(("avc1", "none", "avc1", "none"), start=1):
            path = job_dir / f"{n}.mp4"
            path.write_bytes(b"x" * 100)
            yield {"filepath": str(path), "vcodec": vcodec, "acodec": "mp4a", "width": 1, "height": 2, "duration": 3, "playlist_index": n, "playlist_count": 4}

    job = await run(download, site="TikTok", url="https://www.tiktok.com/@user", kind="video")
    assert (job.status, job.items, job.kinds) == ("done", 4, '{"video": 2, "audio": 2}')
    albums = [args[1] for name, args, _ in bot.calls if name == "send_media_group"]
    assert [[type(m).__name__ for m in album] for album in albums] == [["InputMediaVideo"] * 2, ["InputMediaAudio"] * 2]
    assert "got it from" in albums[0][0].caption and "got it from" not in albums[1][0].caption


async def test_a_download_from_a_silent_server_gets_a_new_link_once(setup):
    cfg, db, bot, queue, run = setup
    calls = []

    async def download(url, kind, job_dir: Path, cfg, extra=(), photos=False, mp3=False, **options):
        calls.append(url)
        if len(calls) == 1:
            raise DownloadError("stalled", "ERROR: video servers a and b don't answer")
        async for info in fake_download(1)(url, kind, job_dir, cfg, extra):
            yield info

    job = await run(download)  # YouTube has one route here: the same one again
    assert (job.status, len(calls)) == ("done", 2)
    job = await run(fake_download(0, error="stalled"))
    assert (job.status, job.error) == ("failed", "stalled")
    assert "isn't answering" in bot.calls[-2][1][1]


def with_youtube_account(queue: JobQueue, tmp_path: Path) -> None:
    from scdlbot.routes import Account, Route
    from scdlbot.ytdlp import Cookies

    cookies = tmp_path / "youtube-cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    account = Account("firefox", "che1", Cookies(str(cookies), cookies), always=("YouTube",))
    queue.routes.update([Route("che1", proxy="http://127.0.0.1:3187")], {}, [account])


async def test_a_job_refused_by_the_limited_account_is_tried_once_more_later(setup, tmp_path):
    cfg, db, bot, queue, run = setup
    with_youtube_account(queue, tmp_path)
    job = await run(fake_download(0, error="blocked"))
    assert job.status == "queued" and bot.calls == []  # back in the queue, nobody is told anything yet
    assert queue.queues["youtube"].get_nowait() is job
    await queue._run(job)
    assert (job.status, job.error) == ("failed", "blocked") and queue.queues["youtube"].empty()
    assert bot.names() == ["send_message", "delete_message"] and not queue.tried_later


async def test_anonymous_downloads_that_are_blocked_fail_right_away(setup):
    cfg, db, bot, queue, run = setup
    job = await run(fake_download(0, error="blocked"))
    assert (job.status, job.error) == ("failed", "blocked") and queue.size() == 0


async def test_downloads_wait_while_the_account_is_paused(setup, tmp_path, monkeypatch):
    import time

    cfg, db, bot, queue, run = setup
    with_youtube_account(queue, tmp_path)
    limit = queue.routes.limits[("YouTube", "che1")]
    limit.until = time.time() + 0.3
    started = time.monotonic()
    job = await run(fake_download(1))
    assert job.status == "done" and time.monotonic() - started >= 0.25
    limit.until = time.time() + 600
    monkeypatch.setattr(jobs_module, "PAUSE_PATIENCE", -1)  # as if it had waited long enough
    download = counted(fake_download(1))
    job = await run(download)
    assert (job.status, job.error, job.route, download.calls) == ("failed", "blocked", "che1", 0)
    job = await run(download, site="SoundCloud", url="https://soundcloud.com/a/b")
    assert job.status == "done"  # other sites don't wait


async def test_links_given_up_after_a_restart_are_asked_for_again(setup):
    cfg, db, bot, queue, run = setup

    async def queued(url: str, message_id: int, age: int) -> Job:
        job = await db.add_job(Job(5, "private", 7, message_id, url, "YouTube", "audio", True, "queued", wait_message_id=message_id + 1))
        await db._run("UPDATE jobs SET created_at = created_at - ? WHERE id = ?", (age, job.id))
        return job

    recent = await queued("https://youtu.be/a", 10, 5 * 3600)
    await queued("https://youtu.be/b", 20, 7 * 3600)
    await queued("https://youtu.be/c", 20, 7 * 3600)  # from the same message
    other = await queued("https://youtu.be/d", 20, 7 * 3600)  # this one after a question, with its own "wait a bit"
    await db._run("UPDATE jobs SET wait_message_id = 25 WHERE id = ?", (other.id,))
    await queue.resume()
    assert [job.id for job in queue.queues["youtube"]._queue] == [recent.id]
    await queue._report_dropped()
    assert bot.names() == ["send_message", "delete_message", "delete_message"]
    (_, (chat_id, text), kwargs), (_, deleted, _), (_, deleted_too, _) = bot.calls
    assert chat_id == 5 and "send it again" in text and kwargs["reply_parameters"].message_id == 20
    assert (deleted, deleted_too) == ((5, 21), (5, 25)) and not queue.dropped


async def test_each_wait_message_goes_away_with_its_own_links(setup):
    """SoundCloud and Bandcamp links start right away (wait message 11), the YouTube one after 🎵 (12), and it's done before Bandcamp."""
    cfg, db, bot, queue, run = setup
    bandcamp = await db.add_job(Job(5, "private", 7, 10, "https://a.bandcamp.com/track/b", "Bandcamp", "audio", True, "queued", wait_message_id=11))

    def deleted():
        return [args for name, args, _ in bot.calls if name == "delete_message"]

    await run(fake_download(1), site="SoundCloud", url="https://soundcloud.com/a/b", wait_message_id=11)
    assert deleted() == []  # Bandcamp still needs it
    await run(fake_download(1), wait_message_id=12)
    assert deleted() == [(5, 12)]
    await queue._run(bandcamp)
    assert deleted() == [(5, 12), (5, 11)]


async def test_links_fail_right_away_while_the_account_is_logged_out(setup, tmp_path):
    from scdlbot import texts
    from scdlbot.routes import PAUSE_STREAK

    cfg, db, bot, queue, run = setup
    queue.cfg = Config(**(vars(cfg) | {"owner_id": 77}))
    with_youtube_account(queue, tmp_path)
    logged_out = counted(fake_download(0, error="logged_out"))
    for _ in range(PAUSE_STREAK):
        await run(logged_out)
    to_owner = [args[1] for name, args, _ in bot.calls if name == "send_message" and args[0] == 77]
    assert len(to_owner) == 1 and "log in again" in to_owner[0]
    assert queue.queues["youtube"].qsize() == PAUSE_STREAK - 1  # before that they got a second chance, as when it's limited

    bot.calls.clear()
    job = await asyncio.wait_for(run(logged_out, message_id=20, wait_message_id=21), 5)  # sent just now, and still it doesn't wait
    assert (job.status, job.error, logged_out.calls) == ("failed", "logged_out", PAUSE_STREAK)
    assert bot.names() == ["send_message", "delete_message"] and bot.calls[0][1] == (5, texts.ERRORS["logged_out"])
    await asyncio.wait_for(queue._run(queue.queues["youtube"].get_nowait()), 5)  # and neither do those that went back to the queue
    assert logged_out.calls == PAUSE_STREAK

    (account,) = queue.routes.accounts.values()
    queue.routes.new_cookies(account.cookies)
    assert (await run(fake_download(1))).status == "done"
