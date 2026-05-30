#!/usr/bin/env python3
"""
Video Processor v2 — Multi-strategy download + transcribe for B站/抖音/YouTube.

YouTube fallback chain:
  1. Subtitles via yt-dlp (manual subs then auto-generated captions)  — fastest
  2. Audio via yt-dlp android client  (bypasses SABR streaming protection, usually best)
  3. Audio via yt-dlp iOS client  (alternative SABR bypass)
  4. Audio via yt-dlp innertube-only  (skip webpage, use API directly)
  5. Audio via yt-dlp with browser cookies
  6. Audio via yt-dlp default  (original behavior)

Bilibili / Douyin use yt-dlp directly (unchanged).

Output: JSON to stdout (same schema as v1).
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
import urllib.error
from typing import Optional

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# yt-dlp executables we know about (ordered by preference)
YTDLP_CANDIDATES = [
    "/tmp/yt-dlp-venv/bin/yt-dlp",          # Python 3.14 venv (preferred — avoids 3.9 SSL issues)
    "/opt/homebrew/bin/yt-dlp",
    "/usr/local/bin/yt-dlp",
]


def _ensure_path():
    os.environ.setdefault("PATH", "")
    paths = os.environ["PATH"].split(":")
    for p in ["/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin"]:
        if p not in paths:
            paths.insert(0, p)
    os.environ["PATH"] = ":".join(paths)


def _find_ytdlp() -> str:
    """Return path to the best available yt-dlp."""
    for p in YTDLP_CANDIDATES:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    # fallback to PATH
    for p in os.environ.get("PATH", "").split(":"):
        candidate = os.path.join(p, "yt-dlp")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return "yt-dlp"  # let subprocess fail with a clear error


_ensure_path()
YTDLP = _find_ytdlp()

SUPPORTED_PLATFORMS = ("bilibili", "douyin", "youtube")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def detect_platform(url: str) -> str:
    if re.search(r'(bilibili\.com|b23\.tv)', url, re.I):
        return 'bilibili'
    if re.search(r'(douyin\.com|iesdouyin\.com)', url, re.I):
        return 'douyin'
    if re.search(r'(youtube\.com|youtu\.be)', url, re.I):
        return 'youtube'
    return 'other'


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
    content = content.lstrip("﻿").replace("\r\n", "\n")

    # Split into blocks
    blocks = re.split(r'\n\n+', content.strip())
    for block in blocks:
        lines = [l.strip() for l in block.split("\n") if l.strip()]
        if not lines:
            continue

        # Skip VTT header / SRT numbering lines
        if lines[0] in ("WEBVTT",):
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
            re.sub(r'<[^>]+>', "", t).strip()
            for t in text_lines
        )
        if text:
            segments.append({
                "start": round(start, 1),
                "end": round(end, 1),
                "text": text,
            })

    return segments


# ---------------------------------------------------------------------------
# YouTube Strategy 1: Subtitles / auto-captions (fast path)
# ---------------------------------------------------------------------------

def strategy_subtitles_ytdlp(url: str, output_dir: str) -> Optional[dict]:
    """Download subtitles/captions via yt-dlp. Returns transcript dict or None."""

    # Approach A: manual subtitles (--write-subs) for common languages
    try:
        cmd = [
            YTDLP,
            "--write-subs",
            "--sub-langs", "en,en-US,en-GB,zh-Hans,zh-Hant,zh,ja,ko",
            "--skip-download",
            "--convert-subs", "srt",
            "--quiet", "--no-warnings",
            "-o", os.path.join(output_dir, "%(id)s"),
            url,
        ]
        run(cmd, desc="Download YouTube subs", timeout=120)
    except Exception:
        pass

    # Find downloaded subtitle file (approach A or B)
    sub_path = None
    for f in sorted(os.listdir(output_dir)):
        if f.endswith((".vtt", ".srt", ".ttml", ".ass")):
            sub_path = os.path.join(output_dir, f)
            break

    # Approach B: auto-generated captions (--write-auto-subs) — try all available
    if not sub_path:
        try:
            cmd = [
                YTDLP,
                "--write-auto-subs",
                "--sub-langs", "all",
                "--skip-download",
                "--quiet", "--no-warnings",
                "-o", os.path.join(output_dir, "%(id)s"),
                url,
            ]
            run(cmd, desc="Download YouTube auto-captions", timeout=120)
            for f in sorted(os.listdir(output_dir)):
                if f.endswith((".vtt", ".srt", ".ttml", ".ass", ".json3")):
                    sub_path = os.path.join(output_dir, f)
                    break
        except Exception:
            pass

    if not sub_path:
        return None

    with open(sub_path, "r", encoding="utf-8", errors="replace") as fh:
        content = fh.read()

    segments = parse_timed_text(content)
    if not segments:
        return None

    # Detect language from filename: VIDEO_ID.lang.ext
    lang = "auto"
    parts = os.path.basename(sub_path).split(".")
    if len(parts) >= 3:
        lang = parts[1]
    # Some downloads produce invalid marker for auto-generated
    if lang.startswith("_") or lang == "":
        lang = "auto"

    full_text = "\n".join(s["text"] for s in segments)
    return {
        "language": lang,
        "language_probability": 1.0,
        "duration_sec": round(segments[-1]["end"], 1),
        "segments": segments,
        "full_text": full_text,
    }


# NOTE: youtubetranscript.com API no longer returns JSON (returns HTML).
# We rely on yt-dlp for subtitles. The direct YouTube timedtext API
# (api/timedtext) also has limited availability.


# ---------------------------------------------------------------------------
# YouTube Strategy 2-6: Audio download (various bypasses)
# ---------------------------------------------------------------------------

def _ytdlp_audio(url: str, output_dir: str,
                 extra_args: Optional[list] = None,
                 timeout: int = 600) -> Optional[str]:
    """Download audio via yt-dlp. Returns MP3 path or None."""
    cmd = [
        YTDLP, "-x", "--audio-format", "mp3",
        "--audio-quality", "0",
        "--no-playlist",
        "--quiet", "--no-warnings",
        "-o", os.path.join(output_dir, "%(id)s.%(ext)s"),
    ]
    if extra_args:
        cmd.extend(extra_args)
    cmd.append(url)

    try:
        run(cmd, desc="Download audio", timeout=timeout)
        mp3 = find_file(output_dir, ".mp3")
        if mp3 and os.path.getsize(mp3) > 1000:
            return mp3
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
# Thumbnail / Screenshots
# ---------------------------------------------------------------------------

def download_thumbnail(url: str, output_dir: str) -> list:
    """Download video thumbnail. Returns list of image paths."""
    # Try yt-dlp thumbnail extraction
    try:
        run([
            YTDLP, "--write-thumbnail", "--skip-download",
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
        if f.endswith((".jpg", ".png", ".webp")) and not f.endswith(".mp3"):
            result.append(os.path.join(output_dir, f))
    return result


# ---------------------------------------------------------------------------
# Transcription (faster-whisper)
# ---------------------------------------------------------------------------

def transcribe(audio_path: str, model_size: str = "large-v3") -> dict:
    """Transcribe audio with faster-whisper. Falls back to smaller model on OOM."""
    from faster_whisper import WhisperModel

    models_to_try = [model_size, "medium", "small", "base", "tiny"]
    last_error = None

    for size in models_to_try:
        try:
            model = WhisperModel(size, device="cpu", compute_type="int8")
            segments, info = model.transcribe(audio_path, beam_size=5, vad_filter=True)

            result = {
                "language": info.language,
                "language_probability": round(info.language_probability, 3),
                "duration_sec": round(info.duration, 1) if info.duration else 0,
                "segments": [],
                "full_text": "",
            }

            text_parts = []
            for seg in segments:
                result["segments"].append({
                    "start": round(seg.start, 1),
                    "end": round(seg.end, 1),
                    "text": seg.text.strip(),
                })
                text_parts.append(seg.text.strip())

            result["full_text"] = "\n".join(text_parts)
            return result
        except Exception as e:
            last_error = e
            if "memory" in str(e).lower() or "cannot allocate" in str(e).lower():
                continue
            raise

    raise RuntimeError(
        f"All Whisper models failed. Last error: {last_error}\n"
        "Try a smaller model with --model-size tiny"
    )


# ---------------------------------------------------------------------------
# YouTube orchestrator
# ---------------------------------------------------------------------------

def process_youtube(url: str, output_dir: str, model_size: str) -> dict:
    """Process YouTube with full fallback chain."""
    result = {"platform": "youtube", "url": url}
    video_id = extract_youtube_id(url)
    issues = []

    # -- Fast path: subtitles (no audio download, no Whisper) --
    transcript = strategy_subtitles_ytdlp(url, output_dir)

    if transcript:
        thumbnails = download_thumbnail(url, output_dir)
        result.update({
            "transcript": transcript,
            "screenshots": thumbnails,
            "duration_sec": transcript["duration_sec"],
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
    transcript = transcribe(audio_path, model_size=model_size)
    thumbnails = download_thumbnail(url, output_dir)
    duration = audio_duration_sec(audio_path)

    result.update({
        "transcript": transcript,
        "screenshots": thumbnails,
        "duration_sec": duration or transcript["duration_sec"],
        "method": "audio",
    })
    return result


# ---------------------------------------------------------------------------
# Bilibili / Douyin (original strategy)
# ---------------------------------------------------------------------------

def process_other(url: str, output_dir: str, model_size: str) -> dict:
    """Bilibili / Douyin — download and transcribe."""
    platform = detect_platform(url)
    result = {"platform": platform, "url": url}

    try:
        audio_path = _ytdlp_audio(url, output_dir)
        if not audio_path:
            raise RuntimeError("Audio download produced no MP3")
    except Exception as e:
        result["error"] = str(e)
        result["hints"] = [
            "Check if the video is available in your region",
            "Try using a different URL format (e.g. b23.tv for Bilibili)",
        ]
        return result

    duration = audio_duration_sec(audio_path)
    transcript = transcribe(audio_path, model_size=model_size)
    thumbnails = download_thumbnail(url, output_dir)

    result.update({
        "transcript": transcript,
        "screenshots": thumbnails,
        "duration_sec": duration or transcript["duration_sec"],
        "audio_path": audio_path,
        "audio_size": human_size(audio_path),
    })
    return result


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Video downloader + transcriber (B站/抖音/YouTube)"
    )
    parser.add_argument("url", help="Video URL")
    parser.add_argument("--output-dir", default=None,
                        help="Working directory (default: temp dir)")
    parser.add_argument("--model-size", default="large-v3",
                        help="Whisper model size (default: large-v3, auto-fallback if OOM)")
    parser.add_argument("--subs-only", action="store_true",
                        help="Only attempt subtitle extraction, skip audio download")
    args = parser.parse_args()

    platform = detect_platform(args.url)
    if platform == "other":
        print(json.dumps({
            "error": "Unsupported platform. Use Bilibili, Douyin, or YouTube URL.",
            "supported": list(SUPPORTED_PLATFORMS),
        }))
        sys.exit(1)

    work_dir = args.output_dir or tempfile.mkdtemp(prefix="vidproc_")
    os.makedirs(work_dir, exist_ok=True)

    if platform == "youtube" and args.subs_only:
        result = {"platform": "youtube", "url": args.url, "work_dir": work_dir}
        transcript = strategy_subtitles_ytdlp(args.url, work_dir)
        if transcript:
            result["transcript"] = transcript
            result["screenshots"] = download_thumbnail(args.url, work_dir)
            result["duration_sec"] = transcript["duration_sec"]
            result["method"] = "subtitles"
        else:
            result["error"] = "No subtitles available"
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0 if "error" not in result else 1)

    try:
        if platform == "youtube":
            result = process_youtube(args.url, work_dir, args.model_size)
        else:
            result = process_other(args.url, work_dir, args.model_size)
    except Exception as e:
        result = {"error": f"Unexpected error: {e}", "platform": platform, "url": args.url}

    result["work_dir"] = work_dir

    if "error" in result:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(1)

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
