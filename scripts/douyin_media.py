"""Bounded Douyin player fallback. No cookie database or profile access."""

import http.client
import json
import math
import os
import re
import shutil
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


DOUYIN_HOSTS = ("douyin.com", "iesdouyin.com")
MEDIA_HOSTS = ("douyinvod.com", "douyinvod.cn", "bytevcloudcdn.com", "ixigua.com")
MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148")


class MediaError(RuntimeError):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code


def host_matches(host, domains):
    host = (host or "").lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def http_status_code(status):
    if status in (404, 410):
        return "not_found"
    if status in (401, 403, 429):
        return "access_blocked"
    return "http_error"


def extractor_error(stderr):
    """Keep useful evidence without disclosing signed URLs, cookie data or paths."""
    stderr = stderr or ""
    for status in (403, 429, 401, 404, 410):
        if re.search(r"\bHTTP(?:\s+Error|/\S+)?\s*:?\s+" + str(status) + r"\b",
                     stderr, re.I):
            return MediaError(http_status_code(status), f"yt-dlp reported HTTP {status}")
    if re.search(r"fresh cookies|captcha|a_bogus|x-bogus|sign in to confirm", stderr, re.I):
        return MediaError("access_blocked", "yt-dlp reported a cookie, signature or verification requirement")
    if re.search(r"unsupported url|no suitable extractor", stderr, re.I):
        return MediaError("unsupported_url", "yt-dlp did not recognize the URL")
    if re.search(r"timed out|timeout", stderr, re.I):
        return MediaError("timeout", "yt-dlp reported a network timeout")
    return MediaError("extractor_failed", "yt-dlp did not return usable media")


class RestrictedRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, domains):
        self.domains = domains

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_allowed_url(newurl, self.domains):
            raise MediaError("unsupported_redirect", "Redirect left the allowed Douyin domains")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def trusted_opener(domains):
    paths = ssl.get_default_verify_paths()
    context = ssl.create_default_context()
    if not paths.cafile and not paths.capath:
        # Some Python.org macOS installations have no OpenSSL CA symlink.
        # Keep verification enabled and use the installed system CA bundle.
        if Path("/etc/ssl/cert.pem").is_file():
            context.load_verify_locations(cafile="/etc/ssl/cert.pem")
        else:
            try:
                import certifi
            except ImportError:
                pass
            else:
                context.load_verify_locations(cafile=certifi.where())
    return urllib.request.build_opener(RestrictedRedirect(domains),
                                       urllib.request.HTTPSHandler(context=context))


def connection_error(exc, detail):
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, ssl.SSLCertVerificationError):
        return MediaError("tls_certificate_error", "Python could not verify the server's TLS certificate")
    if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
        return MediaError("timeout", detail + " (timeout)")
    return MediaError("network_error", detail)


def is_allowed_url(url, domains):
    try:
        parsed = urllib.parse.urlsplit(url)
        return (parsed.scheme == "https" and host_matches(parsed.hostname, domains)
                and not parsed.username and not parsed.password and parsed.port in (None, 443))
    except ValueError:
        return False


def safe_page_url(url):
    p = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((p.scheme, p.hostname or "", p.path, "", ""))


def resolve_video_url(url):
    if not is_allowed_url(url, DOUYIN_HOSTS):
        raise MediaError("unsupported_url", "Use an HTTPS Douyin video or share link")
    resolved = url
    if urllib.parse.urlsplit(url).hostname == "v.douyin.com":
        opener = trusted_opener(DOUYIN_HOSTS)
        try:
            request = urllib.request.Request(url, headers={"User-Agent": MOBILE_UA})
            with opener.open(request, timeout=10) as response:
                resolved = response.geturl()
        except urllib.error.HTTPError as exc:
            # A redirect can expose the video ID even when the share page is blocked.
            resolved = exc.geturl()
            if not re.search(r"/video/\d+(?:/|$)", urllib.parse.urlsplit(resolved).path):
                raise MediaError(http_status_code(exc.code),
                                 f"Share link returned HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise connection_error(exc, "Could not resolve the Douyin share link") from None
    match = re.search(r"/video/(\d+)(?:/|$)", urllib.parse.urlsplit(resolved).path)
    if not match:
        raise MediaError("video_id_missing", "No video ID was found; use the full /video/ link")
    return safe_page_url(resolved), f"https://www.douyin.com/video/{match[1]}", match[1]


def finite_duration(value):
    try:
        seconds = float(value)
        return seconds if math.isfinite(seconds) and seconds > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def probe_audio(path, expected_duration=0.0):
    """Check for an audio stream and reject incomplete media when duration is known."""
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        raise MediaError("no_media", "Download produced an empty file")
    ffprobe = shutil.which("ffprobe")
    duration = 0.0
    if ffprobe:
        try:
            proc = subprocess.run([ffprobe, "-v", "error", "-select_streams", "a:0",
                                   "-show_entries", "stream=index,duration:format=duration",
                                   "-of", "json", os.fspath(path)],
                                  capture_output=True, text=True, timeout=20)
            if proc.returncode:
                raise MediaError("invalid_media", "ffprobe could not read the downloaded file")
            metadata = json.loads(proc.stdout)
            streams = metadata.get("streams", [])
            if not streams:
                raise MediaError("no_audio", "Downloaded file has no audio stream")
            duration = (finite_duration(streams[0].get("duration"))
                        or finite_duration(metadata.get("format", {}).get("duration")))
        except (OSError, subprocess.TimeoutExpired, ValueError):
            raise MediaError("invalid_media", "Could not inspect the downloaded audio stream") from None
    else:
        try:
            import av
        except ImportError:
            raise MediaError("probe_missing", "Install ffprobe or use the Python with faster-whisper/PyAV") from None
        try:
            with av.open(os.fspath(path)) as container:
                if not container.streams.audio:
                    raise MediaError("no_audio", "Downloaded file has no audio stream")
                stream = container.streams.audio[0]
                if stream.duration is not None and stream.time_base is not None:
                    duration = finite_duration(stream.duration * stream.time_base)
                if not duration and container.duration:
                    duration = finite_duration(container.duration / av.time_base)
        except (OSError, ValueError, av.FFmpegError):
            raise MediaError("invalid_media", "PyAV could not read the downloaded file") from None
    expected = finite_duration(expected_duration)
    if expected and (not duration or abs(expected - duration) > max(2, min(8, expected * 0.005))):
        raise MediaError("incomplete_media", f"Audio duration {duration:.1f}s does not match player/source duration {expected:.1f}s")
    return duration


def media_rank(url):
    """Prefer audio; skip DASH video-only tracks, manifests and unrelated requests."""
    if not is_allowed_url(url, MEDIA_HOSTS):
        return None
    p = urllib.parse.urlsplit(url)
    path = p.path.lower()
    if "media-audio" in path:
        return 0
    if "media-video" in path or path.endswith((".mpd", ".m3u8", ".m4s")):
        return None
    if path.endswith((".m4a", ".aac", ".mp3", ".opus", ".wav")):
        return 0
    if path.endswith((".mp4", ".webm")) or "/video/tos/" in path:
        return 1
    return None


def ranked_media(urls):
    return sorted((url for url in dict.fromkeys(urls) if media_rank(url) is not None),
                  key=media_rank)


def fetch_track(url, path, referer, user_agent, deadline):
    """Fetch now, without cookies; reject partial responses and untrusted redirects."""
    if media_rank(url) is None:
        raise MediaError("unsupported_media", "Unsupported or video-only player resource")
    opener = trusted_opener(MEDIA_HOSTS)
    request = urllib.request.Request(url, headers={"Referer": referer, "User-Agent": user_agent})
    try:
        timeout = min(15, deadline - time.monotonic())
        if timeout <= 0:
            raise MediaError("timeout", "Media download timed out")
        with opener.open(request, timeout=timeout) as response:
            if response.headers.get_content_type() in ("text/html", "application/json"):
                raise MediaError("invalid_media", "Player resource returned a web page or JSON")
            content_range = response.headers.get("Content-Range", "")
            if response.status == 206 or content_range:
                match = re.fullmatch(r"bytes 0-(\d+)/(\d+)", content_range)
                if not match or int(match[1]) + 1 != int(match[2]):
                    raise MediaError("incomplete_media", "Player resource returned only a byte range")
            content_length = response.headers.get("Content-Length", "")
            downloaded = 0
            with open(path, "xb") as output:
                while True:
                    if time.monotonic() > deadline:
                        raise MediaError("timeout", "Media download timed out")
                    block = response.read1(256 * 1024)
                    if not block:
                        break
                    output.write(block)
                    downloaded += len(block)
            if content_length.isdecimal() and downloaded != int(content_length):
                raise MediaError("incomplete_media", "Download size did not match Content-Length")
    except urllib.error.HTTPError as exc:
        code = "media_access_blocked" if exc.code in (401, 403, 429) else "media_http_error"
        raise MediaError(code, f"Player resource returned HTTP {exc.code}; capture a fresh audio track") from None
    except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as exc:
        raise connection_error(exc, "Could not complete the player media download") from None


PLAYER_STATE = """
({ tryPlay }) => {
  // The page can also contain a tiny video used as a preload/intro.
  const primary = Array.from(document.querySelectorAll('video')).map(v => {
    const r = v.getBoundingClientRect(), style = getComputedStyle(v);
    const width = Math.min(innerWidth, r.right) - Math.max(0, r.left);
    const height = Math.min(innerHeight, r.bottom) - Math.max(0, r.top);
    const area = width >= 96 && height >= 72 && style.visibility === 'visible'
      ? width * height : 0;
    return { v, area };
  }).filter(item => item.area).sort((a, b) => b.area - a.area)[0];
  const video = primary && primary.v;
  if (video && tryPlay && video.paused) {
    video.muted = true;
    video.play().catch(() => {});
  }
  return {
    hasPlayer: Boolean(video),
    duration: video && Number.isFinite(video.duration) && video.duration > 0 ? video.duration : null,
    title: document.title || '',
    ua: navigator.userAgent,
    urls: performance.getEntriesByType('resource').map(r => r.name)
      .concat(video ? [video.currentSrc] : []).filter(Boolean)
  };
}
"""


def download_with_player(page_url, output_dir):
    try:
        from playwright.sync_api import Error, TimeoutError as BrowserTimeout, sync_playwright
    except ImportError:
        raise MediaError("browser_dependency_missing", "Playwright is not installed in this Python") from None
    try:
        with sync_playwright() as playwright:
            # Isolated headed Chromium: do not read a personal profile or cookie store.
            try:
                browser = playwright.chromium.launch(headless=False, timeout=15000)
            except Error as exc:
                code = "browser_dependency_missing" if "Executable doesn't exist" in str(exc) else "browser_launch_failed"
                raise MediaError(code, "Could not start headed Playwright Chromium") from None
            try:
                context = browser.new_context()
                context.add_init_script(
                    "document.addEventListener('play', e => { "
                    "if (e.target instanceof HTMLVideoElement) e.target.muted = true; }, true);"
                )
                page = context.new_page()
                responses = []
                page.on("response", lambda res: responses.append(res.url)
                        if 200 <= res.status < 300 and media_rank(res.url) is not None else None)
                response = page.goto(page_url, wait_until="domcontentloaded", timeout=18000)
                if response and response.status >= 400:
                    raise MediaError(http_status_code(response.status),
                                     f"Douyin player page returned HTTP {response.status}")
                if not is_allowed_url(page.url, DOUYIN_HOSTS):
                    raise MediaError("unsupported_redirect", "Player navigated outside Douyin")

                deadline = time.monotonic() + 18
                seen = None
                played = False
                state = {"duration": 0}
                urls = []
                while time.monotonic() < deadline:
                    try_play = not played and time.monotonic() + 14 < deadline
                    state = page.evaluate(PLAYER_STATE, {"tryPlay": try_play})
                    if try_play and state["hasPlayer"]:
                        played = True
                    urls = ranked_media(state["urls"] + responses)
                    if state["duration"] and urls:
                        seen = seen or time.monotonic()
                        if media_rank(urls[0]) == 0 or time.monotonic() - seen >= 2:
                            break
                    page.wait_for_timeout(400)
                if not state["duration"] or not urls:
                    raise MediaError("player_media_missing",
                                     "Player did not expose an audio resource with a verifiable duration")
                last_error = None
                media_deadline = time.monotonic() + 150
                for idx, url in enumerate(urls[:4]):
                    part = Path(output_dir) / f"player_{idx}.part"
                    try:
                        fetch_track(url, part, "https://www.douyin.com/", state["ua"], media_deadline)
                        duration = probe_audio(part, state["duration"])
                        path = part.with_suffix(".media")
                        part.rename(path)
                        return str(path), {"title": state["title"].strip(), "duration": duration}
                    except MediaError as exc:
                        last_error = exc
                    finally:
                        part.unlink(missing_ok=True)
                raise last_error
            finally:
                browser.close()
    except BrowserTimeout:
        raise MediaError("timeout", "Douyin player navigation timed out") from None
    except Error as exc:
        network = re.search(r"\bnet::(ERR_[A-Z0-9_]+)\b", str(exc))
        if network:
            raise MediaError("browser_network_error", f"Chromium navigation failed ({network[1]})") from None
        raise MediaError("browser_failed", "Could not read media from the Douyin player") from None
