#!/usr/bin/env python3
"""Download captions or audio and return a timed transcript as JSON."""

import argparse
import html
import importlib.util
import json
import os
import platform as py_platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
from typing import Optional

from douyin_media import (
    DOUYIN_HOSTS, MediaError, download_with_player, extractor_error, host_matches,
    probe_audio, resolve_video_url, safe_page_url,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

def _ensure_path():
    os.environ.setdefault("PATH", "")
    paths = os.environ["PATH"].split(":")
    extra_dirs = [
        os.path.expanduser("~/.local/bin"),
        "/opt/homebrew/bin",
        "/opt/homebrew/sbin",
        "/usr/local/bin",
    ]
    for p in reversed(extra_dirs):
        if p not in paths:
            paths.insert(0, p)
    os.environ["PATH"] = ":".join(paths)


def _find_ytdlp() -> str:
    """Prefer the yt-dlp selected by the current PATH."""
    return shutil.which("yt-dlp") or "yt-dlp"


_ensure_path()
YTDLP = _find_ytdlp()

SUPPORTED_PLATFORMS = ("bilibili", "douyin", "youtube")

YTDLP_ISOLATION_CANDIDATES = (
    "--no-plugin-dirs",
    "--no-js-runtimes",
    "--no-remote-components",
)
_YTDLP_ISOLATION_CACHE: Optional[list[str]] = None

MLX_MODEL_REPOS = {
    "large-v3": "mlx-community/whisper-large-v3-mlx",
    "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
    "turbo": "mlx-community/whisper-large-v3-turbo",
    "medium": "mlx-community/whisper-medium-mlx",
    "small": "mlx-community/whisper-small-mlx",
    "base": "mlx-community/whisper-base-mlx",
    "tiny": "mlx-community/whisper-tiny-mlx",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def detect_platform(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
            return "other"
    except ValueError:
        return "other"
    if host_matches(host, ("bilibili.com", "b23.tv")):
        return "bilibili"
    if host_matches(host, DOUYIN_HOSTS):
        return "douyin"
    if host_matches(host, ("youtube.com", "youtu.be")):
        return "youtube"
    return "other"


def extract_youtube_id(url: str) -> Optional[str]:
    m = re.search(r'(?:v=|youtu\.be/|embed/|shorts/)([a-zA-Z0-9_-]{11})', url)
    return m.group(1) if m else None


def run(cmd: list, desc: str = "", timeout: int = 300) -> str:
    """Run a shell command; return stdout. Raise on non-zero exit."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            msg = f"{desc or cmd[0]} failed (code {r.returncode})"
            if r.stderr.strip():
                msg += f"\nSTDERR: {r.stderr.strip()}"
            raise RuntimeError(msg)
        return r.stdout.strip()
    except FileNotFoundError:
        raise RuntimeError(f"Command not found: {cmd[0]}. Is it installed?")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{desc or cmd[0]} timed out after {timeout}s")


def run_no_raise(cmd: list, desc: str = "", timeout: int = 300) -> Optional[str]:
    """Run command, return stdout or None on any failure."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode == 0:
            return r.stdout.strip()
    except Exception:
        pass
    return None


def _ytdlp_isolation_args() -> list[str]:
    """Return execution-isolation flags supported by the active yt-dlp binary."""
    global _YTDLP_ISOLATION_CACHE
    if _YTDLP_ISOLATION_CACHE is not None:
        return list(_YTDLP_ISOLATION_CACHE)
    help_text = run_no_raise([YTDLP, "--help"], desc="Probe yt-dlp flags", timeout=15) or ""
    supported = [
        flag for flag in YTDLP_ISOLATION_CANDIDATES
        if re.search(rf"(?m)^\s*(?:-\S+,\s*)?{re.escape(flag)}(?:[\s,=]|$)", help_text)
    ]
    _YTDLP_ISOLATION_CACHE = supported
    return list(supported)


def _normalize_subtitle_lang(lang: Optional[str], sample_text: str = "") -> Optional[str]:
    """Normalize platform subtitle tags (e.g. Bilibili ai-zh) for downstream checks."""
    raw = (lang or "").strip()
    lowered = raw.lower()
    if lowered.startswith("ai-"):
        raw = raw[3:]
        lowered = raw.lower()
    if not lowered or lowered == "auto":
        if re.search(r"[\u4e00-\u9fff]", sample_text):
            return "zh"
        return None
    return raw


def find_file(output_dir: str, *extensions: str) -> Optional[str]:
    for f in os.listdir(output_dir):
        if f.endswith(extensions):
            return os.path.join(output_dir, f)
    return None


def audio_duration_sec(path: str) -> float:
    try:
        out = run(["ffprobe", "-v", "error", "-show_entries",
                    "format=duration", "-of", "csv=p=0", path],
                   desc="ffprobe", timeout=30)
        return float(out)
    except Exception:
        return 0.0


def human_size(path: str) -> str:
    """Return human-readable file size."""
    size = os.path.getsize(path)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f}{unit}"
        size /= 1024
    return f"{size:.1f}GB"


# ---------------------------------------------------------------------------
# VTT / SRT parser
# ---------------------------------------------------------------------------

def parse_timed_text(content: str) -> list[dict]:
    """Parse VTT or SRT subtitle content into segments [{start, end, text}]."""
    segments = []

    def _to_sec(ts: str) -> float:
        ts = ts.replace(",", ".")
        parts = ts.split(":")
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        elif len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(parts[0])

    # Remove BOM and normalize line endings
    content = content.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")

    # Split into blocks
    blocks = re.split(r'\n\n+', content.strip())
    for block in blocks:
        lines = [l.strip() for l in block.split("\n") if l.strip()]
        if not lines:
            continue

        # The first cue can share a block with the WEBVTT header.
        if lines[0].startswith("WEBVTT"):
            lines = lines[1:]
            if not lines:
                continue
        if lines[0].isdigit():
            lines = lines[1:]  # remove SRT index line

        # Find the timestamp line
        ts_idx = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if ts_idx is None:
            continue

        m = re.match(r'(\d+[:.,\d]+)\s*-->\s*(\d+[:.,\d]+)', lines[ts_idx])
        if not m:
            continue

        start = _to_sec(m.group(1))
        end = _to_sec(m.group(2))

        # Text lines after the timestamp
        text_lines = lines[ts_idx + 1:]
        # Strip VTT tags like <c> </c>
        text = " ".join(
            html.unescape(re.sub(r'<[^>]+>', "", t)).strip()
            for t in text_lines
        ).strip()
        if segments and text == segments[-1]["text"] and start <= segments[-1]["end"] + 0.5:
            segments[-1]["end"] = round(end, 1)
            continue
        if text:
            segments.append({
                "start": round(start, 1),
                "end": round(end, 1),
                "text": text,
            })

    return segments


# ---------------------------------------------------------------------------
# Subtitle fast-path (YouTube & Bilibili)
# ---------------------------------------------------------------------------

def _subtitle_files(output_dir: str, language: Optional[str]) -> list[str]:
    """Rank only formats the parser understands, preferring human source-language subs."""
    priorities = [
        language, "zh-CN", "zh-Hans", "zh", "ai-zh", "zh-Hant", "zh-HK", "zh-TW",
        "en", "en-US", "en-GB", "ai-en", "ja", "ko",
    ]
    priorities = [value.lower() for value in priorities if value]

    def rank(path: str) -> tuple:
        parts = os.path.basename(path).rsplit(".", 2)
        lang = parts[-2].lower() if len(parts) == 3 else ""
        try:
            position = priorities.index(lang)
        except ValueError:
            position = len(priorities)
        return position, path

    paths = [
        os.path.join(output_dir, name) for name in os.listdir(output_dir)
        if name.lower().endswith((".vtt", ".srt")) and "danmaku" not in name.lower()
    ]
    return sorted(paths, key=rank)


def strategy_subtitles_ytdlp(url: str, output_dir: str,
                             language: Optional[str] = None,
                             include_auto: bool = True) -> Optional[dict]:
    """Try human subtitles (and optionally auto captions); return timed transcript or None."""
    languages = [
        language, "zh-CN", "zh-Hans", "zh", "ai-zh", "zh-Hant", "zh-HK", "zh-TW",
        "en", "en-US", "en-GB", "ai-en", "ja", "ko",
    ]
    languages = list(dict.fromkeys(value for value in languages if value))
    flags = ("--write-subs", "--write-auto-subs") if include_auto else ("--write-subs",)
    isolation = _ytdlp_isolation_args()
    # Keep the native VTT/SRT format; converting every subtitle needs ffmpeg.
    for flag in flags:
        cmd = [YTDLP, *isolation, flag, "--sub-langs", ",".join(languages),
               "--sub-format", "vtt/srt", "--skip-download", "--no-playlist",
               "--quiet", "--no-warnings", "-o", os.path.join(output_dir, "%(id)s"), url]
        try:
            run(cmd, desc="Download subtitles", timeout=120)
        except Exception:
            pass

        for sub_path in _subtitle_files(output_dir, language):
            with open(sub_path, "r", encoding="utf-8", errors="replace") as fh:
                segments = parse_timed_text(fh.read())
            if not segments:
                continue
            parts = os.path.basename(sub_path).rsplit(".", 2)
            raw_lang = parts[-2] if len(parts) == 3 else "auto"
            full_text = "\n".join(s["text"] for s in segments)
            norm_lang = _normalize_subtitle_lang(raw_lang, full_text)
            return {
                "language": norm_lang,
                "raw_language": raw_lang,
                "language_probability": None,
                "duration_sec": round(max(s["end"] for s in segments), 1),
                "segments": segments,
                "full_text": full_text,
            }
    return None


def _bilibili_page_number(*urls: Optional[str]) -> int:
    for candidate in urls:
        if not candidate:
            continue
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(candidate).query)
            raw_p = (qs.get("p") or [None])[0]
            if raw_p is not None and str(raw_p).isdigit():
                return max(1, int(raw_p))
        except Exception:
            continue
    return 1


def _extract_bvid(*candidates: Optional[str]) -> Optional[str]:
    for candidate in candidates:
        if not candidate:
            continue
        m = re.search(r"\b(BV[0-9A-Za-z]{10})\b", candidate)
        if m:
            return m.group(1)
    return None


def _segments_from_bili_items(items: list) -> list[dict]:
    segments: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        try:
            start = round(float(item.get("from", 0.0) or 0.0), 1)
            end = round(float(item.get("to", start) or start), 1)
        except (TypeError, ValueError):
            continue
        raw_content = str(item.get("content") or "")
        text = " ".join(
            html.unescape(re.sub(r"<[^>]+>", "", line)).strip()
            for line in raw_content.splitlines()
        ).strip()
        if not text:
            continue
        if segments and text == segments[-1]["text"] and start <= segments[-1]["end"] + 0.5:
            segments[-1]["end"] = max(segments[-1]["end"], end)
            continue
        segments.append({"start": start, "end": max(start, end), "text": text})
    return segments


def strategy_bilibili_subtitles(url: str, output_dir: str,
                                metadata: Optional[dict] = None) -> Optional[tuple]:
    """Try Bilibili CC/AI subtitles via yt-dlp first, then optional bili CLI for p=1."""
    meta = metadata if isinstance(metadata, dict) else {}
    sub_dir = tempfile.mkdtemp(prefix="bili-subs-", dir=output_dir)
    progress("[bilibili] checking subtitles via yt-dlp")
    transcript = strategy_subtitles_ytdlp(
        url, sub_dir, meta.get("language"), include_auto=False
    )
    if transcript:
        return transcript, "yt-dlp"

    page_num = _bilibili_page_number(url, meta.get("webpage_url"))
    bili_bin = shutil.which("bili")
    if not bili_bin or page_num > 1:
        return None

    target = _extract_bvid(url, meta.get("id"), meta.get("webpage_url")) or url
    progress("[bilibili] checking subtitles via bili CLI")
    raw = run_no_raise(
        [bili_bin, "video", target, "-st", "--subtitle-format", "srt", "--json"],
        desc="Read Bilibili subtitles via bili CLI",
        timeout=45,
    )
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    body = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
    if not isinstance(body, dict):
        return None

    video_info = body.get("video") if isinstance(body.get("video"), dict) else {}
    if video_info.get("title") and not meta.get("title"):
        meta["title"] = video_info["title"]
    if video_info.get("duration_seconds") and not meta.get("duration"):
        meta["duration"] = video_info["duration_seconds"]

    sub = body.get("subtitle") if isinstance(body.get("subtitle"), dict) else {}
    if not sub.get("available"):
        return None
    segments = _segments_from_bili_items(sub.get("items") or [])
    if not segments and isinstance(sub.get("text"), str) and "-->" in sub["text"]:
        segments = parse_timed_text(sub["text"])
    if not segments:
        return None

    full_text = "\n".join(s["text"] for s in segments)
    norm_lang = _normalize_subtitle_lang(sub.get("lan") or sub.get("language"), full_text)
    return ({
        "language": norm_lang,
        "language_probability": None,
        "duration_sec": round(max(s["end"] for s in segments), 1),
        "segments": segments,
        "full_text": full_text,
    }, "bili-cli")


# ---------------------------------------------------------------------------
# YouTube Strategy 2-6: Audio download (various bypasses)
# ---------------------------------------------------------------------------

def _ytdlp_audio(url: str, output_dir: str,
                 extra_args: Optional[list] = None,
                 timeout: int = 600) -> Optional[str]:
    """Download the best available audio without lossy MP3 transcoding."""
    cmd = [
        YTDLP, *_ytdlp_isolation_args(),
        "-f", "bestaudio/best", "--no-playlist", "--write-info-json",
        "--quiet", "--no-warnings",
        "-o", os.path.join(output_dir, "%(id)s.%(ext)s"),
    ]
    if extra_args:
        cmd.extend(extra_args)
    cmd.append(url)

    try:
        run(cmd, desc="Download audio", timeout=timeout)
        media = find_file(output_dir, ".m4a", ".webm", ".mp3", ".opus", ".ogg", ".mp4")
        if media and os.path.getsize(media) > 1000:
            return media
    except Exception:
        pass
    return None


def strategy_audio_android(url: str, output_dir: str) -> Optional[str]:
    """Audio download via android client (bypasses SABR streaming)."""
    return _ytdlp_audio(url, output_dir, extra_args=[
        "--extractor-args", "youtube:player_client=android;skip=webpage",
    ])


def strategy_audio_ios(url: str, output_dir: str) -> Optional[str]:
    """Audio download via iOS client (alternative SABR bypass)."""
    return _ytdlp_audio(url, output_dir, extra_args=[
        "--extractor-args", "youtube:player_client=ios;skip=webpage",
    ])


def strategy_audio_innertube(url: str, output_dir: str) -> Optional[str]:
    """Audio via innertube API only (skip webpage fetch)."""
    return _ytdlp_audio(url, output_dir, extra_args=[
        "--extractor-args", "youtube:skip=webpage",
    ])


def strategy_audio_cookies(url: str, output_dir: str) -> Optional[str]:
    """Audio with browser cookies from any available browser."""
    for browser in ["chrome", "safari", "firefox", "brave", "edge"]:
        try:
            path = _ytdlp_audio(url, output_dir, extra_args=[
                "--cookies-from-browser", browser,
            ], timeout=300)
            if path:
                return path
        except Exception:
            continue
    return None


def strategy_audio_default(url: str, output_dir: str) -> Optional[str]:
    """Original yt-dlp approach (no extras)."""
    return _ytdlp_audio(url, output_dir)


# ---------------------------------------------------------------------------
# Douyin-specific downloader (single extractor attempt, then player)
# ---------------------------------------------------------------------------

def strategy_douyin_ytdlp(url: str, output_dir: str) -> tuple:
    cmd = [YTDLP, "--ignore-config", *_ytdlp_isolation_args(),
           "-f", "bestaudio/best", "--no-playlist",
           "--write-info-json", "--no-progress", "--quiet",
           "--retries", "0", "--extractor-retries", "0", "--socket-timeout", "12",
           "-o", os.path.join(output_dir, "%(id)s.%(ext)s"), url]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=75)
    except FileNotFoundError:
        raise MediaError("ytdlp_missing", "yt-dlp was not found on PATH") from None
    except subprocess.TimeoutExpired:
        raise MediaError("timeout", "yt-dlp timed out after 75s") from None
    if proc.returncode:
        raise extractor_error(proc.stderr)
    path = find_file(output_dir, ".m4a", ".webm", ".mp3", ".opus", ".ogg", ".mp4", ".mkv", ".aac")
    if not path:
        raise MediaError("no_media", "yt-dlp completed without an audio file")
    metadata = downloaded_metadata(output_dir)
    metadata["duration"] = probe_audio(path, metadata.get("duration"))
    return path, metadata


# ---------------------------------------------------------------------------
# Thumbnail / Screenshots
# ---------------------------------------------------------------------------

def download_thumbnail(url: str, output_dir: str) -> list:
    """Download video thumbnail. Returns list of image paths."""
    # Try yt-dlp thumbnail extraction
    try:
        run([
            YTDLP, *_ytdlp_isolation_args(),
            "--write-thumbnail", "--skip-download",
            "--no-playlist", "--quiet", "--no-warnings",
            "-o", os.path.join(output_dir, "%(id)s.%(ext)s"),
            url,
        ], desc="Thumbnail", timeout=60)
    except Exception:
        pass

    # Also try direct YouTube CDN thumbnails
    video_id = extract_youtube_id(url)
    if video_id:
        for name in ["maxresdefault", "hqdefault", "mqdefault", "sddefault"]:
            img_url = f"https://img.youtube.com/vi/{video_id}/{name}.jpg"
            img_path = os.path.join(output_dir, f"yt_{name}.jpg")
            try:
                urllib.request.urlretrieve(img_url, img_path)
            except Exception:
                continue
            # Stop once we get a valid image (maxres is biggest, but may 404)
            if os.path.getsize(img_path) > 1000:
                break

    # Collect results
    result = []
    for f in os.listdir(output_dir):
        if f.lower().endswith((".jpg", ".png", ".webp")):
            result.append(os.path.join(output_dir, f))
    return result


# ---------------------------------------------------------------------------
# Transcription (Apple Silicon MLX GPU fast-path + faster-whisper fallback)
# ---------------------------------------------------------------------------

def progress(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


_MLX_RUNNER_CACHE: Optional[tuple] = None
_MLX_RUNNER_PROBED = False


def _is_apple_silicon() -> bool:
    return sys.platform == "darwin" and py_platform.machine() == "arm64"


def _find_mlx_runner() -> Optional[tuple]:
    """Locate mlx_whisper either in the current Python or an isolated uv/pipx tool."""
    global _MLX_RUNNER_CACHE, _MLX_RUNNER_PROBED
    if _MLX_RUNNER_PROBED:
        return _MLX_RUNNER_CACHE
    _MLX_RUNNER_PROBED = True
    if not _is_apple_silicon():
        return None
    if importlib.util.find_spec("mlx_whisper") is not None:
        _MLX_RUNNER_CACHE = ("inproc", None)
        return _MLX_RUNNER_CACHE

    candidates: list[str] = []
    mlx_cli = shutil.which("mlx_whisper")
    if mlx_cli and os.path.isfile(mlx_cli):
        try:
            with open(mlx_cli, "r", encoding="utf-8", errors="ignore") as fh:
                first_line = fh.readline().strip()
            if first_line.startswith("#!"):
                shebang_cmd = first_line[2:].strip().split()
                if shebang_cmd:
                    py_path = shebang_cmd[-1] if os.path.basename(shebang_cmd[0]) == "env" else shebang_cmd[0]
                    if os.path.isfile(py_path):
                        candidates.append(py_path)
        except OSError:
            pass
    candidates.extend([
        os.path.expanduser("~/.local/share/uv/tools/mlx-whisper/bin/python"),
        "/opt/homebrew/bin/python3",
        "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12",
    ])
    seen = set()
    for py_bin in candidates:
        if not py_bin or py_bin in seen or not os.path.isfile(py_bin):
            continue
        seen.add(py_bin)
        if run_no_raise([py_bin, "-c", "import mlx_whisper"], timeout=8) is not None:
            _MLX_RUNNER_CACHE = ("subproc", py_bin)
            return _MLX_RUNNER_CACHE
    return None


_MLX_SUBPROC_HELPER = """
import json, sys, mlx_whisper
audio_path, repo, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
res = mlx_whisper.transcribe(audio_path, path_or_hf_repo=repo)
payload = {
    "language": res.get("language"),
    "segments": [
        {"start": float(s.get("start", 0.0)), "end": float(s.get("end", 0.0)), "text": str(s.get("text") or "")}
        for s in (res.get("segments") or [])
    ],
}
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, ensure_ascii=False)
"""


def _is_memory_error(exc: BaseException) -> bool:
    return isinstance(exc, MemoryError) or any(
        marker in str(exc).lower()
        for marker in ("out of memory", "cannot allocate", "bad_alloc", "insufficient memory")
    )


def _transcribe_mlx(audio_path: str, model_size: str, *,
                    work_dir: Optional[str], duration_hint: float,
                    runner: tuple) -> dict:
    from contextlib import nullcontext

    runner_kind, runner_py = runner
    model_order = ["large-v3", "medium", "small", "base", "tiny"]
    models_to_try = model_order[model_order.index(model_size):] if model_size in model_order else [model_size]
    partial_path = os.path.join(work_dir, "segments.partial.jsonl") if work_dir else None

    for size in models_to_try:
        repo = MLX_MODEL_REPOS.get(size, size)
        started = time.monotonic()
        state = ("mlx decoding", 0, 0.0, duration_hint)
        stop = threading.Event()

        def heartbeat():
            while not stop.wait(30):
                phase, count, end, duration = state
                total = f"/{duration:.0f}s" if duration else ""
                progress(f"[transcribe] {phase}; {count} segments; audio {end:.0f}s{total}; "
                         f"elapsed {time.monotonic() - started:.0f}s")

        duration_note = f"; audio duration {duration_hint:.0f}s" if duration_hint else ""
        progress(f"[transcribe] mlx-whisper {size} (Apple Silicon MLX GPU){duration_note}")
        worker = threading.Thread(target=heartbeat, daemon=True)
        worker.start()
        try:
            if runner_kind == "inproc":
                import mlx_whisper  # type: ignore
                raw_res = mlx_whisper.transcribe(audio_path, path_or_hf_repo=repo)
            else:
                fd, tmp_json = tempfile.mkstemp(prefix="mlx_out_", suffix=".json", dir=work_dir)
                os.close(fd)
                try:
                    proc = subprocess.run(
                        [runner_py, "-c", _MLX_SUBPROC_HELPER, audio_path, repo, tmp_json],
                        capture_output=True, text=True,
                    )
                    if proc.returncode != 0:
                        raise RuntimeError(proc.stderr.strip() or f"mlx-whisper exited with {proc.returncode}")
                    with open(tmp_json, "r", encoding="utf-8") as fh:
                        raw_res = json.load(fh)
                finally:
                    try:
                        os.unlink(tmp_json)
                    except OSError:
                        pass

            rows = []
            with (open(partial_path, "w", encoding="utf-8") if partial_path else nullcontext()) as partial:
                for seg in (raw_res.get("segments") or []):
                    text = str(seg.get("text") or "").strip()
                    if not text:
                        continue
                    start = round(float(seg.get("start", 0.0)), 1)
                    end = round(float(seg.get("end", start)), 1)
                    row = {"start": start, "end": max(start, end), "text": text}
                    rows.append(row)
                    if partial:
                        partial.write(json.dumps(row, ensure_ascii=False) + "\n")
                        partial.flush()
                    state = ("mlx decoding", len(rows), row["end"], duration_hint)

            if not rows:
                raise RuntimeError("mlx-whisper returned an empty transcript")
            duration = round(duration_hint, 1) if duration_hint else rows[-1]["end"]
            full_text = "\n".join(row["text"] for row in rows)
            result = {
                "language": _normalize_subtitle_lang(raw_res.get("language"), full_text),
                "language_probability": None,
                "duration_sec": duration,
                "segments": rows,
                "full_text": full_text,
                "model_size": size,
                "backend": "mlx-whisper",
            }
            if partial_path and os.path.exists(partial_path):
                os.unlink(partial_path)
            progress(f"[transcribe] done (mlx-whisper); {len(rows)} segments; elapsed {time.monotonic() - started:.0f}s")
            return result
        except Exception as exc:
            if not _is_memory_error(exc) or size == models_to_try[-1]:
                raise
            state = ("retrying smaller MLX model", 0, 0.0, duration_hint)
            progress(f"[transcribe] mlx-whisper {size} ran out of memory; retrying with a smaller model")
        finally:
            stop.set()
            worker.join()
    raise RuntimeError("mlx-whisper exhausted candidate models")


def _transcribe_faster_whisper(audio_path: str, model_size: str, *,
                               work_dir: Optional[str], duration_hint: float) -> dict:
    """Stream partial segments and report activity during faster-whisper CPU/int8 decode."""
    from contextlib import nullcontext
    from faster_whisper import WhisperModel

    model_order = ["large-v3", "medium", "small", "base", "tiny"]
    models_to_try = model_order[model_order.index(model_size):] if model_size in model_order else [model_size]
    partial_path = os.path.join(work_dir, "segments.partial.jsonl") if work_dir else None
    for size in models_to_try:
        started = time.monotonic()
        state = ("loading model", 0, 0.0, duration_hint)
        stop = threading.Event()

        def heartbeat():
            while not stop.wait(30):
                phase, count, end, duration = state
                total = f"/{duration:.0f}s" if duration else ""
                progress(f"[transcribe] {phase}; {count} segments; audio {end:.0f}s{total}; "
                         f"elapsed {time.monotonic() - started:.0f}s")

        duration_note = f"; audio duration {duration_hint:.0f}s" if duration_hint else ""
        progress(f"[transcribe] faster-whisper {size} (CPU/int8){duration_note}")
        worker = threading.Thread(target=heartbeat, daemon=True)
        worker.start()
        try:
            with (open(partial_path, "w", encoding="utf-8") if partial_path else nullcontext()) as partial:
                model = WhisperModel(size, device="cpu", compute_type="int8")
                state = ("reading audio", 0, 0.0, duration_hint)
                segments, info = model.transcribe(audio_path, beam_size=5, vad_filter=True)
                duration = round(info.duration, 1) if info.duration else duration_hint
                state = ("decoding", 0, 0.0, duration)
                rows = []
                for seg in segments:
                    text = seg.text.strip()
                    if not text:
                        continue
                    row = {"start": round(seg.start, 1), "end": round(seg.end, 1), "text": text}
                    rows.append(row)
                    if partial:
                        partial.write(json.dumps(row, ensure_ascii=False) + "\n")
                        partial.flush()
                    state = ("decoding", len(rows), row["end"], duration)
                if not rows:
                    raise RuntimeError("Whisper returned an empty transcript")
            result = {
                "language": info.language,
                "language_probability": round(info.language_probability, 3),
                "duration_sec": duration,
                "segments": rows,
                "full_text": "\n".join(row["text"] for row in rows),
                "model_size": size,
                "backend": "faster-whisper",
            }
            if partial_path:
                os.unlink(partial_path)
            progress(f"[transcribe] done; {len(rows)} segments; elapsed {time.monotonic() - started:.0f}s")
            return result
        except Exception as exc:
            if not _is_memory_error(exc) or size == models_to_try[-1]:
                raise
            # A new attempt starts from the beginning and replaces the partial file.
            state = ("retrying smaller model", 0, 0.0, duration_hint)
            progress(f"[transcribe] {size} ran out of memory; retrying with a smaller model")
        finally:
            stop.set()
            worker.join()
    raise RuntimeError("faster-whisper exhausted candidate models")


def transcribe(audio_path: str, model_size: str = "large-v3", *,
               work_dir: Optional[str] = None, duration_hint: float = 0.0,
               backend: str = "auto") -> dict:
    """Prefer Apple Silicon MLX GPU when available; seamlessly fall back to faster-whisper."""
    if backend not in ("auto", "mlx", "faster-whisper"):
        raise ValueError(f"Unsupported transcription backend: {backend}")

    if backend in ("auto", "mlx"):
        runner = _find_mlx_runner()
        if runner is not None:
            try:
                return _transcribe_mlx(
                    audio_path, model_size,
                    work_dir=work_dir, duration_hint=duration_hint, runner=runner,
                )
            except Exception as exc:
                if backend == "mlx":
                    raise
                progress(f"[transcribe] mlx-whisper unavailable/failed ({exc}); falling back to faster-whisper")
        elif backend == "mlx":
            if not _is_apple_silicon():
                raise RuntimeError("mlx-whisper requires macOS Apple Silicon (arm64)")
            raise RuntimeError(
                "mlx-whisper is not installed. See references/setup-guide.md "
                "(e.g. `uv tool install --python 3.12 mlx-whisper`)."
            )

    return _transcribe_faster_whisper(
        audio_path, model_size, work_dir=work_dir, duration_hint=duration_hint,
    )


# ---------------------------------------------------------------------------
# YouTube / Bilibili / Douyin orchestrators
# ---------------------------------------------------------------------------

def video_metadata(url: str) -> dict:
    """Best-effort metadata to choose source-language captions and report title."""
    try:
        raw = run([YTDLP, *_ytdlp_isolation_args(),
                   "--dump-single-json", "--skip-download",
                   "--no-playlist", "--quiet", "--no-warnings", url],
                  desc="Read video metadata", timeout=90)
        info = json.loads(raw)
        return {
            key: info[key]
            for key in ("title", "language", "duration", "id", "webpage_url")
            if info.get(key)
        }
    except Exception:
        return {}


def downloaded_metadata(output_dir: str) -> dict:
    """Read yt-dlp metadata saved with the downloaded media."""
    for name in os.listdir(output_dir):
        if name.endswith(".info.json"):
            try:
                with open(os.path.join(output_dir, name), encoding="utf-8") as fh:
                    info = json.load(fh)
                return {key: info[key] for key in ("title", "language", "duration") if info.get(key)}
            except (OSError, ValueError):
                continue
    return {}


def _public_metadata(metadata: dict) -> dict:
    return {k: metadata[k] for k in ("title", "language", "duration") if metadata.get(k)}


def process_youtube(url: str, output_dir: str, model_size: str,
                    backend: str = "auto") -> dict:
    """Process YouTube with full fallback chain."""
    result = {"platform": "youtube", "url": url}
    metadata = video_metadata(url)
    result.update(_public_metadata(metadata))
    issues = []

    # -- Fast path: subtitles (no audio download, no Whisper) --
    transcript = strategy_subtitles_ytdlp(url, output_dir, metadata.get("language"))

    if transcript:
        thumbnails = download_thumbnail(url, output_dir)
        result.update({
            "transcript": transcript,
            "screenshots": thumbnails,
            "duration_sec": metadata.get("duration") or transcript["duration_sec"],
            "method": "subtitles",
        })
        return result

    issues.append("no_subtitles")

    # -- Audio download with fallback chain --
    audio_strategies = [
        ("android", strategy_audio_android),
        ("ios", strategy_audio_ios),
        ("innertube", strategy_audio_innertube),
        ("cookies", strategy_audio_cookies),
        ("default", strategy_audio_default),
    ]

    audio_path = None
    for name, fn in audio_strategies:
        try:
            path = fn(url, output_dir)
            if path and os.path.getsize(path) > 1000:
                audio_path = path
                break
        except Exception as e:
            issues.append(f"audio_{name}: {type(e).__name__}")
            continue

    if not audio_path:
        result["error"] = (
            "YouTube download failed after trying: subtitles, "
            + ", ".join(n for n, _ in audio_strategies) + ".\n"
            + "Issues encountered:\n  - " + "\n  - ".join(issues)
        )
        return result

    # Transcribe
    result["audio_path"] = audio_path
    result["audio_size"] = human_size(audio_path)
    duration = audio_duration_sec(audio_path)
    transcript = transcribe(
        audio_path, model_size=model_size, work_dir=output_dir,
        duration_hint=duration, backend=backend,
    )
    thumbnails = download_thumbnail(url, output_dir)

    result.update({
        "transcript": transcript,
        "screenshots": thumbnails,
        "duration_sec": duration or transcript["duration_sec"],
        "method": "audio",
    })
    return result


# ---------------------------------------------------------------------------
# Douyin / Local / Bilibili
# ---------------------------------------------------------------------------

def process_douyin(url: str, output_dir: str, model_size: str,
                   backend: str = "auto") -> dict:
    result = {"platform": "douyin", "url": safe_page_url(url), "strategy_log": []}

    def record(name, code, detail, status="failed"):
        result["strategy_log"].append({"strategy": name, "status": status, "code": code, "detail": detail})

    def fail(code, detail):
        result.update(error=detail, error_code=code)
        if code == "not_found":
            actions = ["Check whether this exact video still opens in your browser; confirm its visibility."]
        elif code == "video_id_missing":
            actions = ["Open the share link and use the full https://www.douyin.com/video/… URL."]
        elif code == "transcription_failed":
            actions = ["Fix the reported transcription issue and retry with --from-file using audio_path."]
        else:
            actions = ["Open the video in a normal browser. If it plays there, use a local audio/video file with --from-file."]
            if any(row["code"] == "browser_dependency_missing" for row in result["strategy_log"]):
                actions.append("See references/setup-guide.md for Playwright and Chromium in the active Python.")
            if any(row["code"] == "access_blocked" for row in result["strategy_log"]):
                actions.append("An extractor or page access error does not establish that the video was deleted.")
        result["next_actions"] = actions
        return result

    progress("[douyin] resolving video URL")
    try:
        resolved, page_url, video_id = resolve_video_url(url)
    except MediaError as exc:
        record("resolve", exc.code, str(exc))
        return fail(exc.code, str(exc))
    record("resolve", "ok", "Resolved the video ID", "ok")
    result.update(resolved_url=resolved, browser_url=page_url, video_id=video_id)

    for name, strategy in (("yt-dlp", strategy_douyin_ytdlp), ("player", download_with_player)):
        progress(f"[douyin] trying {name}")
        attempt_dir = tempfile.mkdtemp(prefix=name + "-", dir=output_dir)
        try:
            audio_path, metadata = strategy(page_url, attempt_dir)
        except MediaError as exc:
            record(name, exc.code, str(exc))
            progress(f"[douyin] {name}: {exc}")
            continue
        record(name, "ok", "Obtained an audio stream", "ok")
        break
    else:
        extractor, player = result["strategy_log"][-2:]
        code = player["code"]
        # An extractor API 404 alone is not evidence that the actual video is gone.
        detail = player["detail"]
        if code != "not_found" and extractor["code"] == "access_blocked":
            detail = f"{extractor['detail']}; {detail}"
        return fail(code, detail)

    duration = metadata.get("duration") or 0.0
    result.update({key: metadata[key] for key in ("title", "language") if metadata.get(key)})
    result.update(audio_path=audio_path, audio_size=human_size(audio_path), audio_strategy=name)
    try:
        transcript = transcribe(
            audio_path, model_size=model_size, work_dir=output_dir,
            duration_hint=duration, backend=backend,
        )
    except Exception as exc:
        return fail("transcription_failed", f"Media was obtained, but transcription failed: {exc}")
    result.update(transcript=transcript, screenshots=[], duration_sec=duration or transcript["duration_sec"], method="audio")
    return result


def process_local(path: str, title: Optional[str], output_dir: str,
                  model_size: str, backend: str = "auto") -> dict:
    path = os.path.abspath(os.path.expanduser(path))
    duration = probe_audio(path)
    transcript = transcribe(
        path, model_size=model_size, work_dir=output_dir,
        duration_hint=duration, backend=backend,
    )
    return {
        "platform": "local", "title": title or os.path.splitext(os.path.basename(path))[0],
        "audio_path": path, "audio_size": human_size(path), "method": "audio",
        "duration_sec": duration or transcript["duration_sec"], "transcript": transcript, "screenshots": [],
    }


def process_bilibili(url: str, output_dir: str, model_size: str,
                     backend: str = "auto") -> dict:
    """Process Bilibili video — try CC/AI subtitles first, fall back to audio + Whisper."""
    result = {"platform": "bilibili", "url": url}
    metadata = video_metadata(url)
    sub_hit = strategy_bilibili_subtitles(url, output_dir, metadata)
    result.update(_public_metadata(metadata))

    if sub_hit:
        transcript, sub_source = sub_hit
        thumbnails = download_thumbnail(url, output_dir)
        result.update({
            "transcript": transcript,
            "screenshots": thumbnails,
            "duration_sec": metadata.get("duration") or transcript["duration_sec"],
            "method": "subtitles",
            "subtitle_source": sub_source,
        })
        return result

    progress("[bilibili] no usable subtitles; downloading audio for transcription")
    try:
        audio_path = _ytdlp_audio(url, output_dir)
        if not audio_path:
            raise RuntimeError("Audio download produced no usable media file")
    except Exception as e:
        result["error"] = str(e)
        result["hints"] = [
            "Check if the video is available in your region",
            "Try using a different URL format (e.g. b23.tv for Bilibili)",
        ]
        return result

    result.update(downloaded_metadata(output_dir))
    duration = audio_duration_sec(audio_path)
    transcript = transcribe(
        audio_path, model_size=model_size, work_dir=output_dir,
        duration_hint=duration, backend=backend,
    )
    thumbnails = download_thumbnail(url, output_dir)

    result.update({
        "transcript": transcript,
        "screenshots": thumbnails,
        "duration_sec": duration or transcript["duration_sec"],
        "audio_path": audio_path,
        "audio_size": human_size(audio_path),
        "method": "audio",
    })
    return result


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Video downloader + transcriber (B站/抖音/YouTube)"
    )
    parser.add_argument("url", nargs="?", help="Video URL")
    parser.add_argument("--from-file", metavar="PATH", help="Transcribe an existing audio/video file without downloading")
    parser.add_argument("--title", help="Optional title for --from-file")
    parser.add_argument("--output-dir", default=None,
                        help="Working directory (default: temp dir)")
    parser.add_argument("--model-size", default="medium",
                        help="Whisper model size (default: medium; falls back on memory errors)")
    parser.add_argument("--backend", choices=("auto", "mlx", "faster-whisper"), default="auto",
                        help="Transcription backend: auto (prefer MLX on Apple Silicon, fallback faster-whisper), mlx, or faster-whisper")
    parser.add_argument("--subs-only", action="store_true",
                        help="Only attempt subtitle extraction (YouTube/Bilibili), skip audio download")
    args = parser.parse_args()

    if bool(args.url) == bool(args.from_file) or (args.title and not args.from_file):
        print(json.dumps({"error": "Provide either a video URL or --from-file PATH; --title is for local files only."}))
        sys.exit(2)

    platform = "local" if args.from_file else detect_platform(args.url)
    if platform == "other":
        print(json.dumps({
            "error": "Unsupported platform. Use Bilibili, Douyin, or YouTube URL.",
            "supported": list(SUPPORTED_PLATFORMS),
        }))
        sys.exit(1)

    if args.subs_only and platform not in ("youtube", "bilibili"):
        print(json.dumps({"error": "--subs-only is supported for YouTube and Bilibili only"}))
        sys.exit(2)

    work_dir = args.output_dir or tempfile.mkdtemp(prefix="vidproc_")
    os.makedirs(work_dir, exist_ok=True)

    if args.subs_only:
        result = {"platform": platform, "url": args.url, "work_dir": work_dir}
        metadata = video_metadata(args.url)
        if platform == "youtube":
            result.update(_public_metadata(metadata))
            transcript = strategy_subtitles_ytdlp(args.url, work_dir, metadata.get("language"))
            sub_source = "yt-dlp"
        else:
            sub_hit = strategy_bilibili_subtitles(args.url, work_dir, metadata)
            result.update(_public_metadata(metadata))
            transcript, sub_source = sub_hit if sub_hit else (None, None)

        if transcript:
            result["transcript"] = transcript
            result["screenshots"] = download_thumbnail(args.url, work_dir)
            result["duration_sec"] = metadata.get("duration") or transcript["duration_sec"]
            result["method"] = "subtitles"
            if platform == "bilibili" and sub_source:
                result["subtitle_source"] = sub_source
        else:
            result["error"] = "No subtitles available"
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0 if "error" not in result else 1)

    try:
        if platform == "local":
            result = process_local(args.from_file, args.title, work_dir, args.model_size, backend=args.backend)
        elif platform == "youtube":
            result = process_youtube(args.url, work_dir, args.model_size, backend=args.backend)
        elif platform == "douyin":
            result = process_douyin(args.url, work_dir, args.model_size, backend=args.backend)
        else:
            result = process_bilibili(args.url, work_dir, args.model_size, backend=args.backend)
    except MediaError as exc:
        result = {"error": str(exc), "error_code": exc.code, "platform": platform}
    except Exception as exc:
        result = {"error": f"Processing failed: {exc}", "platform": platform}
        if args.url:
            result["url"] = safe_page_url(args.url) if platform == "douyin" else args.url

    result["work_dir"] = work_dir

    if "error" in result:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(1)

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
