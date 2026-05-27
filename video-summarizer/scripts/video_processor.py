#!/usr/bin/env python3
"""
Video Processor for video-summarizer skill.
Downloads audio + screenshots from Bilibili/Douyin, transcribes with Whisper.

Usage:
    python video_processor.py <video_url> [--output-dir <dir>] [--model-size <size>]

Output:
    JSON to stdout with keys: transcript, screenshots, metadata, duration_sec
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

# Ensure common tool paths are in PATH (Homebrew on Apple Silicon)
os.environ.setdefault("PATH", "")
paths = os.environ["PATH"].split(":")
for p in ["/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin"]:
    if p not in paths:
        paths.insert(0, p)
os.environ["PATH"] = ":".join(paths)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def detect_platform(url: str) -> str:
    """Return 'bilibili', 'douyin', 'youtube', or 'other'."""
    if re.search(r'(bilibili\.com|b23\.tv)', url, re.I):
        return 'bilibili'
    if re.search(r'(douyin\.com|iesdouyin\.com)', url, re.I):
        return 'douyin'
    if re.search(r'(youtube\.com|youtu\.be)', url, re.I):
        return 'youtube'
    return 'other'


def run(cmd: list, desc: str = "", timeout: int = 300) -> str:
    """Run a shell command; raise on error."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            msg = f"{desc} failed:\nSTDERR: {r.stderr.strip()}"
            if r.stdout.strip():
                msg += f"\nSTDOUT: {r.stdout.strip()}"
            raise RuntimeError(msg)
        return r.stdout.strip()
    except FileNotFoundError:
        raise RuntimeError(f"Command not found: {cmd[0]}. Is it installed?")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{desc} timed out after {timeout}s")


def audio_duration_sec(path: str) -> float:
    """Get audio duration via ffprobe."""
    try:
        out = run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration", "-of", "csv=p=0", path],
            desc="Get audio duration"
        )
        return float(out)
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# Stage 1: Download audio
# ---------------------------------------------------------------------------

def download_audio(url: str, output_dir: str) -> str:
    """Download audio as MP3 using yt-dlp. Returns path to audio file."""
    out_template = os.path.join(output_dir, "%(id)s.%(ext)s")
    run(
        [
            "yt-dlp",
            "-x",                          # extract audio
            "--audio-format", "mp3",
            "--audio-quality", "0",        # best quality
            "-o", out_template,
            "--no-playlist",
            "--quiet",
            "--no-warnings",
            url,
        ],
        desc="Download audio",
        timeout=600,
    )
    # Find the downloaded file
    for f in os.listdir(output_dir):
        if f.endswith(".mp3"):
            return os.path.join(output_dir, f)
    raise RuntimeError("Audio download produced no MP3 file.")


# ---------------------------------------------------------------------------
# Stage 2: Extract screenshots
# ---------------------------------------------------------------------------

def extract_screenshots(url: str, output_dir: str, count: int = 5) -> list:
    """Download thumbnail frames from the video. Returns list of image paths."""
    screenshots = []
    out_template = os.path.join(output_dir, "frame_%(page_number)03d.jpg")

    # yt-dlp can write thumbnail but not arbitrary frames.
    # Use ffmpeg to extract frames if we have a downloaded video, OR
    # use yt-dlp --write-thumbnail for a single thumbnail.
    # For simplicity: download thumbnail via yt-dlp.
    thumb_template = os.path.join(output_dir, "%(id)s.%(ext)s")
    try:
        run(
            [
                "yt-dlp",
                "--write-thumbnail",
                "--skip-download",
                "--no-playlist",
                "--quiet",
                "--no-warnings",
                "-o", thumb_template,
                url,
            ],
            desc="Download thumbnail",
            timeout=120,
        )
    except RuntimeError:
        pass  # thumbnail is optional

    for f in os.listdir(output_dir):
        if f.startswith("frame_") and f.endswith((".jpg", ".png", ".webp")):
            screenshots.append(os.path.join(output_dir, f))

    # If no frames extracted, try thumbnails
    if not screenshots:
        for f in os.listdir(output_dir):
            if f.endswith((".jpg", ".png", ".webp")) and not f.endswith(".mp3"):
                screenshots.append(os.path.join(output_dir, f))

    return screenshots


# ---------------------------------------------------------------------------
# Stage 3: Transcribe with faster-whisper
# ---------------------------------------------------------------------------

def transcribe(audio_path: str, model_size: str = "large-v3") -> dict:
    """Transcribe audio with faster-whisper. Returns dict with segments + full text."""
    from faster_whisper import WhisperModel

    model = WhisperModel(model_size, device="cpu", compute_type="int8")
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


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Download + transcribe video")
    parser.add_argument("url", help="Bilibili or Douyin video URL")
    parser.add_argument("--output-dir", default=None,
                        help="Working directory (default: temp dir)")
    parser.add_argument("--model-size", default="large-v3",
                        help="Whisper model size (default: large-v3)")
    args = parser.parse_args()

    platform = detect_platform(args.url)
    if platform == "other":
        print(json.dumps({"error": f"Unsupported platform. URL must be Bilibili, Douyin, or YouTube."}))
        sys.exit(1)

    work_dir = args.output_dir or tempfile.mkdtemp(prefix="vidproc_")
    os.makedirs(work_dir, exist_ok=True)

    result = {"platform": platform, "url": args.url, "work_dir": work_dir}

    try:
        # Step 1: download audio
        audio_path = download_audio(args.url, work_dir)
        duration = audio_duration_sec(audio_path)
        result["audio_path"] = audio_path
        result["duration_sec"] = round(duration, 1)

        # Step 2: extract screenshots
        screenshots = extract_screenshots(args.url, work_dir)
        result["screenshots"] = screenshots

        # Step 3: transcribe
        transcript = transcribe(audio_path, model_size=args.model_size)
        result["transcript"] = transcript

    except RuntimeError as e:
        result["error"] = str(e)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(1)

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
