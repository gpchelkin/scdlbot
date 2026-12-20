from datetime import UTC, datetime

import pytest
from telegram import Chat, Message, MessageEntity

from scdlbot.config import Config
from scdlbot.links import AUDIO, VIDEO, classify, clean_url, find_links, needs_login, resolve

CFG = Config()


@pytest.mark.parametrize(
    ("url", "site", "kind"),
    [
        ("https://soundcloud.com/falling-ethics/jk-flesh-static-demon", "SoundCloud", AUDIO),
        ("m.soundcloud.com/artist/sets/album", "SoundCloud", AUDIO),
        ("https://soundcloud.com/artist/likes", "SoundCloud", AUDIO),
        ("https://soundcloud.com/artist/sets/album/s-PrIvAtE", "SoundCloud", AUDIO),
        ("https://on.soundcloud.com/AbCdE", "SoundCloud", AUDIO),
        ("https://shitmat.bandcamp.com/track/amen-babylon-2016-mix", "Bandcamp", AUDIO),
        ("youtu.be/Mdzy5RKn434", "YouTube", AUDIO),
        ("https://music.youtube.com/watch?v=abc", "YouTube", AUDIO),
        ("https://www.youtube.com/playlist?list=PL6D1DFED7726BF7AC", "YouTube", AUDIO),
        ("https://www.youtube.com/shorts/hYBkmz_q9jc", "YouTube", VIDEO),
        ("https://m.youtube.com/shorts/hYBkmz_q9jc?feature=share", "YouTube", VIDEO),
        ("https://www.tiktok.com/@user/video/123", "TikTok", VIDEO),
        ("https://www.instagram.com/reel/CtZbNhtrJv3/", "Instagram", VIDEO),
        ("https://x.com/user/status/123", "Twitter", VIDEO),
        ("https://twitter.com/user/status/123", "Twitter", VIDEO),
        ("https://twitter.com/thecybergunny/status/1783930694407790959/video/1", "Twitter", VIDEO),
        ("https://x.com/i/status/123", "Twitter", VIDEO),
        ("https://t.co/NjDC0orve0", "Twitter", VIDEO),
    ],
)
def test_known_sites(url, site, kind):
    link = classify(url, CFG, unknown_sites=False)
    assert link is not None
    assert (link.site, link.kind) == (site, kind)


@pytest.mark.parametrize(
    "url",
    [
        "https://soundcloud.com/you/likes",
        "https://soundcloud.com/artist",  # profile page
        "https://www.youtube.com/@channel",
        "https://www.youtube.com/shorts",
        "https://bandcamp.com",
        "https://x.com/user",
        "https://t.me/channel/123",
        "https://example.com/song.mp3",  # unknown site
        "ftp://soundcloud.com/a/b",
    ],
)
def test_rejected(url):
    assert classify(url, CFG, unknown_sites=False) is None


def test_known_site_rules_apply_with_unknown_sites_too():
    for url in ("https://soundcloud.com/you/likes", "https://www.youtube.com/@channel", "https://x.com/user", "https://www.instagram.com/reels/audio/123/"):
        assert classify(url, CFG, unknown_sites=True) is None, url


def test_unknown_sites():
    link = classify("https://www.mixcloud.com/dj/set/", CFG, unknown_sites=True)
    assert link is not None and link.site == "mixcloud.com" and link.kind == AUDIO
    assert classify("https://s.chollo.to/pLmcOG.png", CFG, unknown_sites=True) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://music.apple.com/ru/album/and-in-that-dirt-we-glow-forever-green-ep/6821385280",
        "https://music.apple.com/us/song/x/123",
        "https://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy?si=x",
        "https://open.spotify.com/intl-de/track/6rqhFgbbKwnb9MLmUQDhG6",
        "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
    ],
)
def test_drm_only_music_is_not_tried(url):
    assert classify(url, CFG, unknown_sites=True) is None


def test_podcasts_of_drm_only_services_are_tried():
    for url in ("https://podcasts.apple.com/ru/podcast/x/id123?i=456", "https://open.spotify.com/episode/0Q86acNRm6V9GYx55SXKwf"):
        assert classify(url, CFG, unknown_sites=True) is not None, url


def test_domain_lists():
    cfg = Config(blacklist_domains=frozenset({"soundcloud.com"}))
    assert classify("https://soundcloud.com/a/b", cfg, unknown_sites=True) is None
    cfg = Config(whitelist_domains=frozenset({"youtu.be"}))
    assert classify("https://soundcloud.com/a/b", cfg, unknown_sites=True) is None
    assert classify("https://youtu.be/x", cfg, unknown_sites=False) is not None


def test_fragment_dropped_and_host_lowercased():
    link = classify("https://SoundCloud.com/a/b#t=1:00", CFG, unknown_sites=False)
    assert link is not None and link.url == "https://soundcloud.com/a/b"


@pytest.mark.parametrize(
    ("url", "original", "site"),
    [
        ("https://fxtwitter.com/user/status/123", "https://x.com/user/status/123", "Twitter"),
        ("https://d.fxtwitter.com/user/status/123", "https://x.com/user/status/123", "Twitter"),
        ("fixvx.com/user/status/123?s=20", "https://x.com/user/status/123?s=20", "Twitter"),
        ("https://www.oginstagram.com/reel/CtZbNhtrJv3/", "https://www.instagram.com/reel/CtZbNhtrJv3/", "Instagram"),
        ("https://kkinstagram.com/p/CtZbNhtrJv3/?igsh=abc", "https://www.instagram.com/p/CtZbNhtrJv3/?igsh=abc", "Instagram"),
        ("https://tnktok.com/@user/video/123", "https://www.tiktok.com/@user/video/123", "TikTok"),
        ("http://koutube.com/watch?v=abc", "https://www.youtube.com/watch?v=abc", "YouTube"),
    ],
)
def test_preview_fixing_sites_are_the_original_sites(url, original, site):
    link = classify(url, CFG, unknown_sites=False)
    assert link is not None and (link.url, link.site) == (original, site)


def test_preview_fixing_sites_follow_the_original_sites_rules():
    assert classify("https://fxtwitter.com/user", CFG, unknown_sites=True) is None  # a profile, like x.com/user
    assert classify("https://rxddit.com/r/videos/comments/abc/title/", CFG, unknown_sites=False) is None  # Reddit is an unknown site
    link = classify("https://rxddit.com/r/videos/comments/abc/title/", CFG, unknown_sites=True)
    assert link is not None and (link.url, link.site) == ("https://www.reddit.com/r/videos/comments/abc/title/", "reddit.com")
    assert classify("https://fxtwitter.com/user/status/123", Config(blacklist_domains=frozenset({"x.com"})), unknown_sites=True) is None
    link = classify("https://notfxtwitter.com/user/status/123", CFG, unknown_sites=True)  # not an alias, just a similar name
    assert link is not None and link.site == "notfxtwitter.com"


def test_find_links_from_text_and_caption():
    text = "hey 🎶 https://soundcloud.com/a/b and youtu.be/x and again https://soundcloud.com/a/b and a text link"
    entities = [
        MessageEntity(MessageEntity.URL, 7, 26),  # offsets are UTF-16 units: the emoji takes 2
        MessageEntity(MessageEntity.URL, 38, 10),
        MessageEntity(MessageEntity.URL, 59, 26),
        MessageEntity(MessageEntity.TEXT_LINK, 92, 9, url="https://x.com/u/status/1"),
    ]
    message = Message(1, datetime.now(UTC), Chat(1, "private"), text=text, entities=entities)
    links = find_links(message, CFG, unknown_sites=False)
    assert [link.url for link in links] == ["https://soundcloud.com/a/b", "https://youtu.be/x", "https://x.com/u/status/1"]


def test_config_from_env(monkeypatch):
    monkeypatch.setenv("TG_BOT_API", "http://127.0.0.1:8081")
    monkeypatch.setenv("PROXIES", ",http://127.0.0.1:3187,direct")
    monkeypatch.setenv("NO_FLOOD_CHAT_IDS", "-100123, -100456")
    monkeypatch.setenv("MAX_CONVERT_FILE_SIZE", "350_000_000")
    monkeypatch.setenv("YTDLP_ARGS", "--js-runtimes node --impersonate 'chrome'")
    cfg = Config.from_env()
    assert cfg.local_mode
    assert cfg.max_tg_file_size == 1_900_000_000
    assert cfg.proxies == (None, "http://127.0.0.1:3187", None)
    assert cfg.no_flood_chat_ids == {-100123, -100456}
    assert cfg.max_convert_file_size == 350_000_000
    assert cfg.ytdlp_args == ("--js-runtimes", "node", "--impersonate", "chrome")


async def test_resolve_t_co_like_a_non_browser():
    import httpx

    seen_agents = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_agents.append(request.headers["user-agent"])
        if request.url.host == "t.co":  # real t.co: browsers get a 200 JavaScript page, anything else a redirect
            if "Firefox" in request.headers["user-agent"]:
                return httpx.Response(200, html="<meta http-equiv=refresh>")
            return httpx.Response(301, headers={"location": "https://twitter.com/thecybergunny/status/1783930694407790959/video/1"})
        if request.url.host == "on.soundcloud.com":
            return httpx.Response(302, headers={"location": "https://soundcloud.com/dynamq/squingylive"})
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), headers={"User-Agent": "Mozilla/5.0 Firefox/140.0"}) as client:
        link = await resolve(classify("https://t.co/NjDC0orve0", CFG, False), CFG, client, unknown_sites=False)
        assert link is not None and (link.site, link.kind, link.shortener) == ("Twitter", VIDEO, False)
        assert link.url == "https://twitter.com/thecybergunny/status/1783930694407790959/video/1"
        assert seen_agents[0] == "curl/8.5.0"  # a generic tool, nothing that identifies the bot

        seen_agents.clear()
        link = await resolve(classify("https://on.soundcloud.com/7Fw1d", CFG, False), CFG, client, unknown_sites=False)
        assert link is not None and link.url == "https://soundcloud.com/dynamq/squingylive"
        assert seen_agents[0] == "Mozilla/5.0 Firefox/140.0"  # other short links keep the usual browser user agent


@pytest.mark.parametrize(
    ("url", "site", "handle", "clean"),
    [
        # Short links lead to a page without the user and with the sharer's codes:
        (
            "https://www.tiktok.com/@/video/7597891508473482499?_r=1&_d=secCgYIASAH&u_code=f1c9b84ahfdihl&share_item_id=7597891508473482499&utm_source=short_fallback",
            "TikTok", "cooper5087", "https://www.tiktok.com/@cooper5087/video/7597891508473482499",
        ),
        ("https://www.tiktok.com/@cooper5087/video/7597891508473482499?is_from_webapp=1", "TikTok", None, "https://www.tiktok.com/@cooper5087/video/7597891508473482499"),
        ("https://www.tiktok.com/@user/photo/123?_t=x", "TikTok", "user", "https://www.tiktok.com/@user/photo/123"),
        ("https://x.com/SpaceX/status/1732824684683784516/photo/2?s=20&t=abc", "Twitter", "SpaceX", "https://x.com/SpaceX/status/1732824684683784516"),
        ("https://www.instagram.com/reel/DAh2ZZjxk1x/?igsh=MWQ1ZGUxMzBkMA==", "Instagram", "someone", "https://www.instagram.com/reel/DAh2ZZjxk1x/"),
        # yt-dlp's webpage_url is clean already for YouTube and SoundCloud; unknown sites stay as they are:
        ("https://www.youtube.com/watch?v=jNQXAC9IVRw", "YouTube", None, "https://www.youtube.com/watch?v=jNQXAC9IVRw"),
        ("https://example.com/watch?id=5&utm_source=x", "example.com", None, "https://example.com/watch?id=5&utm_source=x"),
    ],
)  # fmt: skip
def test_clean_url(url, site, handle, clean):
    assert clean_url(url, site, handle) == clean


def test_links_only_for_logged_in_users():
    assert needs_login("https://www.instagram.com/stories/moda_center/4019824129981216758?utm_source=ig_story_item_share", "Instagram")
    assert not needs_login("https://www.instagram.com/reel/DezbaVWtsM3/", "Instagram")
    assert not needs_login("https://example.com/stories/x/1", "example.com")


def test_which_links_have_a_video_besides_the_audio():
    def video(url):
        return classify(url, CFG, unknown_sites=True).video

    assert video("https://www.youtube.com/watch?v=jNQXAC9IVRw") and video("https://youtu.be/x") and video("https://vimeo.com/76979871")
    assert not video("https://soundcloud.com/a/b") and not video("https://www.youtube.com/shorts/x")  # audio only / video already
    assert not video("https://www.tiktok.com/@u/video/1")


def test_yandex_music_is_unsupported_for_now():
    for unknown_sites in (False, True):
        assert classify("https://music.yandex.com/album/1/track/2", CFG, unknown_sites) is None


@pytest.mark.parametrize(
    ("url", "site", "key"),
    [
        ("https://youtu.be/jNQXAC9IVRw?si=AbC", "YouTube", "jNQXAC9IVRw"),
        ("https://music.youtube.com/watch?v=jNQXAC9IVRw&list=PL6D1DFED", "YouTube", "jNQXAC9IVRw"),
        ("https://www.youtube.com/shorts/jNQXAC9IVRw", "YouTube", "shorts/jNQXAC9IVRw"),  # better quality than behind other links
        ("https://www.youtube.com/playlist?list=PL6D1DFED7726BF7AC", "YouTube", None),
        ("https://soundcloud.com/a/b?utm_source=clipboard", "SoundCloud", "a/b"),
        ("https://soundcloud.com/a/b/s-SeCret", "SoundCloud", "a/b/s-SeCret"),
        ("https://soundcloud.com/a/sets/b", "SoundCloud", "a/sets/b"),  # its files are playlist items, so they're never saved
        ("https://api.soundcloud.com/tracks/123", "SoundCloud", None),
        ("https://www.instagram.com/reel/CtZbNhtrJv3/", "Instagram", None),
        ("https://example.com/a", "example.com", None),
    ],
)
def test_file_key(url, site, key):
    from scdlbot.links import file_key

    assert file_key(url, site, AUDIO, False) == (key and f"{site} {key} audio")


def test_file_key_tells_settings_apart():
    from scdlbot.links import file_key

    url = "https://youtu.be/jNQXAC9IVRw"
    keys = [file_key(url, "YouTube", kind, mp3) for kind, mp3 in ((AUDIO, False), (AUDIO, True), (VIDEO, False), (VIDEO, True))]
    assert len(set(keys)) == 3 and keys[2] == keys[3]  # Always MP3 doesn't change videos
