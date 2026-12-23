"""Run yt-dlp as a subprocess and stream downloaded files as soon as each one is ready.

The exact command is logged, so any failure can be reproduced by hand in a shell.
"""

import asyncio
import json
import logging
import os
import shlex
import shutil
import sys
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from scdlbot.config import Config
from scdlbot.links import PHOTO, VIDEO, clean_url, site_by_name
from scdlbot.media import Item, kill, oom_first

log = logging.getLogger(__name__)

# Keep m4a (AAC) and mp3 as they are, convert anything else (opus, vorbis...) to mp3:
AUDIO_ARGS = ["-f", "ba[ext=m4a]/ba[ext=mp3]/ba/b", "-x", "--audio-format", "m4a>m4a/mp3>mp3/mp3", "--audio-quality", "0", "--embed-metadata", "--embed-thumbnail"]
# "Always MP3" setting, for players that don't know m4a: the best audio, converted to VBR V2 mp3 (~200 kbps on average).
# LAME picks the bitrate per frame; the sources are 128-160 kbps AAC/Opus, so CBR 320 would only make files ~1.6x bigger.
MP3_ARGS = ["-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", "2", "--embed-metadata", "--embed-thumbnail"]
# Prefer h264 + AAC in mp4, which plays everywhere in Telegram. Up to 720p for short videos (TikTok, reels, Shorts),
# 480p for videos of sites that are audio by default (YouTube): they can be hours long, ~4 MB a minute at 480p.
SHORT_VIDEO_HEIGHT, LONG_VIDEO_HEIGHT = 720, 480


def video_args(height: int = SHORT_VIDEO_HEIGHT) -> list[str]:
    return ["-S", f"vcodec:h264,res:{height},acodec:aac,ext:mp4:m4a", "--merge-output-format", "mp4"]


def video_height(default_kind: str) -> int:
    """Video quality for a link: short videos come from sites whose links are video by default."""
    return SHORT_VIDEO_HEIGHT if default_kind == VIDEO else LONG_VIDEO_HEIGHT


# Unknown sites behind Cloudflare's bot check: the generic extractor fetches the page like a browser (curl_cffi):
GENERIC_ARGS = ["--extractor-args", "generic:impersonate"]
# Info printed as one JSON line per finished file:
FIELDS = (
    "filepath,title,track,artist,uploader,uploader_id,channel,duration,width,height,vcodec,acodec,"
    "description,playlist_index,playlist_count,webpage_url,playlist_webpage_url,media_type"
)
# Posts with photos (Instagram): yt-dlp skips entries without video, but with these options it still saves
# their image as the entry's thumbnail, and prints where (before giving up on the entry with "No video formats found").
# No --convert-thumbnails: yt-dlp would convert webp/heic photos only after printing their path, and delete that file;
# media.ensure_jpeg converts them instead.
PHOTO_ARGS = ["--ignore-no-formats-error", "--write-thumbnail", "-O", f"before_dl:%(.{{format_id,__files_to_move,{FIELDS}}})j"]

# Error codes by yt-dlp output patterns (lowercase), first match wins. Each code has a text in texts.ERRORS.
ERRORS = (
    ("too_large", ("larger than max-filesize",)),
    ("drm", ("drm protected",)),
    ("no_media", ("no video could be found in this tweet", "is not a video")),  # if Twitter's embed endpoint couldn't give photos or text either
    ("live", ("live event", "is live", "premieres in", "is_live", "live stream")),
    ("region", ("not available in your country", "not made this video available in your country", "geo restrict", "blocked it in your country", "from your location")),
    # Age or audience limits (YouTube "confirm your age", Instagram "can't be seen by certain audiences"), before "login":
    ("restricted", ("age-restricted", "inappropriate for some users", "confirm your age", "certain audiences", "isn't available to everyone")),
    # The site limits or blocks our IP: bot checks, rate limits ("This content isn't available, try again later.
    # Your account has been rate-limited by YouTube for up to an hour"), HTTP 403/429. Before "login" and "unavailable":
    (
        "blocked",
        ("not a bot", "rate-limited", "rate limit", "try again later", "too many requests", "http error 429", "http error 403", "ip address is blocked"),
    ),
    # Can't reach the site through this route: no IPv6 address, proxy down, connection refused or reset:
    (
        "network",
        (
            "failed to resolve",
            "name or service not known",
            "temporary failure in name resolution",
            "network is unreachable",
            "connection refused",
            "connection reset",
            "unable to connect to proxy",
            "proxyerror",
            "could not bind",
            "couldn't connect",
        ),
    ),
    # The server doesn't answer, e.g. YouTube's video servers (see ytdlp_run):
    ("stalled", ("don't answer", "timed out")),
    # "Unable to extract user id": Instagram stories without a login, with the stories fix of yt-dlp PR 17885
    ("login", ("sign in to", "login required", "--cookies", "requires authentication", "private video", "unable to extract user id")),
    # Nothing to download but DRM formats or preview images: YouTube does this to logged-in clients for some videos (see jobs):
    ("formats", ("requested format is not available",)),
    # Bandcamp pages with nothing to play, even in a browser (2026-12): an album page without tracks (physical-only
    # releases), a track page whose track data is null:
    (
        "unavailable",
        (
            "unavailable",
            "isn't available",
            "has been removed",
            "http error 404",
            "does not exist",
            "not found",
            "no video formats",
            "the page doesn't contain any tracks",
            '[bandcamp] extractor failed to obtain "id"',
        ),
    ),
    ("unsupported", ("unsupported url",)),
)


# yt-dlp's warning when YouTube has ended the session its cookies belong to. Only then does a bot check mean "log in again":
# YouTube shows logged-in accounts bot checks too, when it limits them.
LOGGED_OUT = "account cookies are no longer valid"


class DownloadError(Exception):
    """unexplained: yt-dlp gave no error line (it crashed, was killed, or found nothing), so it may well work through another route.
    try_later: the site is limiting the account that always logs in to it, so the job should go back to the queue (see jobs)."""

    def __init__(self, code: str, details: str = "", unexplained: bool = False):
        super().__init__(f"{code}: {details}" if details else code)
        self.code = code
        self.unexplained = unexplained
        self.try_later = False


def classify_error(lines: list[str]) -> str:
    text = "\n".join(line for line in lines if line.startswith("ERROR") or "max-filesize" in line).lower()
    for code, patterns in ERRORS:
        if any(p in text for p in patterns):
            return code
    return "failed"


class Cookies:
    """A local cookies.txt, a URL to download it from (to download_to), or firefox:PROFILE[:URL_OF_COOKIES_SQLITE].

    PROFILE is the path of a Firefox profile directory, or a profile name in ~/.mozilla/firefox.
    """

    def __init__(self, spec: str, download_to: Path):
        self.url = None
        self.file: Path | None = None
        self.browser = None
        if spec.startswith("firefox:"):
            _, profile, *url = spec.split(":", 2)
            self.browser = f"firefox:{profile}"
            directory = Path(profile) if Path(profile).is_absolute() else Path.home() / ".mozilla" / "firefox" / profile
            self.file = directory / "cookies.sqlite"
            self.url = url[0] if url else None
        elif spec.startswith(("http://", "https://")):
            self.url = spec
            self.file = download_to
        elif spec:
            self.file = Path(spec).expanduser()

    async def refresh(self, client: httpx.AsyncClient) -> bool:
        """Download the cookies again, if they come from a URL. True if they changed."""
        if not (self.url and self.file):
            return False
        try:
            response = await client.get(self.url, follow_redirects=True, timeout=30)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("Could not refresh cookies: %s", exc)
            return False
        changed = not self.file.exists() or self.file.read_bytes() != response.content
        self.file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = self.file.with_suffix(".tmp")
        temp.touch(mode=0o600)  # an account's session: only the bot may read it
        temp.chmod(0o600)
        temp.write_bytes(response.content)
        temp.replace(self.file)
        log.info("Cookies refreshed: %s", self.file)
        return changed

    def describe(self) -> str:
        """Where they come from, fit for logs and alerts."""
        return url_for_logs(self.url) if self.url else str(self.file)

    def args(self, job_dir: Path) -> list[str]:
        if not (self.file and self.file.exists()):
            return []  # not downloaded (yet): go without cookies rather than fail every download
        if self.browser:
            return ["--cookies-from-browser", self.browser]
        # yt-dlp writes cookies back on exit, so each run gets its own copy:
        shutil.copyfile(self.file, job_dir / "cookies.txt")
        (job_dir / "cookies.txt").chmod(0o600)  # the job dir is readable by a local Bot API server
        return ["--cookies", str(job_dir / "cookies.txt")]


def url_for_logs(url: str) -> str:
    """A proxy URL fit for logs and alerts: http://user:pw@host:port becomes http://host:port."""
    parts = urlsplit(url)
    host = f"[{parts.hostname}]" if ":" in (parts.hostname or "") else parts.hostname
    return f"{parts.scheme}://{host}{f':{parts.port}' if parts.port else ''}"


def command_for_logs(command: list[str]) -> str:
    """The command as a shell line to reproduce it by hand, with the proxy's user and password left out."""
    return shlex.join(url_for_logs(arg) if previous == "--proxy" else arg for previous, arg in zip(["", *command[:-1]], command, strict=True))


def build_command(url: str, kind: str, job_dir: Path, cfg: Config, extra: list[str], photos: bool = False, mp3: bool = False, height: int = SHORT_VIDEO_HEIGHT) -> list[str]:
    return [
        sys.executable, "-m", "scdlbot.ytdlp_run", "--ignore-config", url,  # yt-dlp with YouTube's backup video servers
        "-P", str(job_dir), "-o", "%(playlist_index|)03d%(playlist_index&_|)s%(title).80B [%(id)s].%(ext)s",
        "-O", f"after_move:%(.{{{FIELDS}}})j", "--no-quiet", "--no-progress", "--no-playlist",
        "-I", f"1:{cfg.max_playlist_items}", "--max-filesize", str(cfg.max_convert_file_size), "--cache-dir", str(cfg.cache_dir),
        "--ppa", f"ffmpeg:-threads {cfg.ffmpeg_threads}",
        *(video_args(height) if kind == VIDEO else MP3_ARGS if mp3 else AUDIO_ARGS), *(PHOTO_ARGS if photos else ()), *GENERIC_ARGS,
        *extra, *cfg.ytdlp_args,
    ]  # fmt: skip


def _remember(text: str, tail: deque[str], errors: list[str]) -> None:
    tail.append(text)
    if text.startswith("ERROR") and len(errors) < 100:
        errors.append(text)
    log.debug("yt-dlp: %s", text)


async def _collect(stream: asyncio.StreamReader, tail: deque[str], errors: list[str]) -> None:
    async for line in stream:
        _remember(line.decode(errors="replace").rstrip(), tail, errors)


async def download(
    url: str, kind: str, job_dir: Path, cfg: Config, extra: list[str] = (), photos: bool = False, mp3: bool = False, height: int = SHORT_VIDEO_HEIGHT
) -> AsyncIterator[dict]:
    """Yield yt-dlp info (with "filepath") for every finished file; raise DownloadError if nothing or not everything was downloaded.

    With photos=True, photos are yielded too, with "_photo": True.
    Use with contextlib.aclosing(), so the process is killed as soon as the caller stops iterating.
    """
    command = build_command(url, kind, job_dir, cfg, list(extra), photos, mp3, height)
    log.info("Running: %s", command_for_logs(command))
    process = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        # TMPDIR: temp files (e.g. yt-dlp's copy of the Firefox cookie DB) go to the job dir, deleted even if yt-dlp is killed.
        # DENO_DIR: deno's cache (yt-dlp runs deno for YouTube), next to yt-dlp's own, instead of ~/.cache.
        start_new_session=True, limit=1 << 20,
        env=os.environ | {"PYTHONUNBUFFERED": "1", "TMPDIR": str(job_dir), "DENO_DIR": str(cfg.cache_dir / "deno")},
    )  # fmt: skip
    oom_first(process)
    tail: deque[str] = deque(maxlen=50)
    errors: list[str] = []
    stderr = asyncio.create_task(_collect(process.stderr, tail, errors))
    count = photo_count = 0
    expected = 1  # files: one, or one per playlist entry (up to MAX_PLAYLIST_ITEMS)
    try:
        while True:
            try:
                async with asyncio.timeout(cfg.dl_timeout):  # restarts for every item
                    line = await process.stdout.readline()
            except TimeoutError:
                raise DownloadError("timeout") from None
            if not line:
                break
            text = line.decode(errors="replace").rstrip()
            if text.startswith("{"):
                info = json.loads(text)
                if "filepath" not in info:  # printed before a download (PHOTO_ARGS): only entries without video matter
                    if info.get("format_id") or not info.get("__files_to_move"):
                        continue
                    info["filepath"] = next(iter(info.pop("__files_to_move").values()))
                    info["_photo"] = True
                    photo_count += 1
                count += 1
                if info.get("playlist_index") is not None:  # a playlist of unknown size can't be complete before the cap
                    expected = max(expected, min(info.get("playlist_count") or cfg.max_playlist_items, cfg.max_playlist_items))
                yield info
            else:
                _remember(text, tail, errors)
        await stderr
        code = await process.wait()
    finally:
        kill(process)
        stderr.cancel()
    if photo_count:  # every saved photo also counts as a failed entry for yt-dlp
        errors = [line for line in errors if "No video formats found" not in line]
    failed = errors if photo_count else code
    if failed and count >= expected:
        # yt-dlp reports some errors it then gets past, e.g. "Did not get any data blocks" for an HLS fragment it downloads again
        log.info("yt-dlp reported errors, but every file arrived: %s", "; ".join(errors)[-500:])
    elif failed or not count:
        error = classify_error(errors or list(tail))
        if error == "blocked" and any(LOGGED_OUT in line for line in tail):
            error = "logged_out"
        if errors:
            raise DownloadError(error, "; ".join(errors)[-500:])
        # No error line: yt-dlp's last lines say how far it got
        if any(line.startswith("[Bandcamp") and "Downloading 0 items" in line for line in tail):
            error = "unavailable"  # an album whose tracks can't be played on its page either
        last = "; ".join(line for line in list(tail)[-3:] if line)[-400:] or "no output"
        raise DownloadError(error, f"yt-dlp exited with {code} and no error line, last: {last}", unexplained=error == "failed")


def to_item(info: dict, kind: str, site: str | None = None) -> Item:
    title = info.get("track") or info.get("title")
    performer = info.get("artist")
    if not performer and title and " - " in title:  # "Artist - Title", common on SoundCloud and YouTube
        performer, title = title.split(" - ", 1)
    uploader = info.get("uploader") or info.get("channel")
    duration = info.get("duration")
    author_name, author_handle, author_url = uploader, None, None
    if (known := site_by_name(site or "")) and known.author:
        author_name = info.get(known.author.name)
        author_handle = str(info.get(known.author.handle) or "").lstrip("@") or None
        author_url = known.author.url.format(author_handle) if author_handle else None
    source_url, playlist_url = info.get("webpage_url"), info.get("playlist_webpage_url")
    return Item(
        path=Path(info["filepath"]),
        kind=PHOTO if info.get("_photo") else kind,
        title=title,
        performer=performer or uploader,
        duration=round(duration) if duration else None,
        width=info.get("width"),
        height=info.get("height"),
        vcodec=info.get("vcodec"),
        author_name=author_name,
        author_handle=author_handle,
        author_url=author_url,
        source_url=clean_url(source_url, site or "", author_handle) if source_url else None,
        playlist_url=clean_url(playlist_url, site or "", author_handle) if playlist_url else None,
        description=info.get("description"),
        playlist_index=info.get("playlist_index"),
        playlist_count=info.get("playlist_count"),
        short=info.get("media_type") == "short",
    )
