#!/usr/bin/env python3
"""Verify a finished video summary against its ordered source segments."""

import argparse
import bisect
import json
import re
import sys
import unicodedata
from pathlib import Path


SECTIONS = ("摘要", "亮点汇总", "关键词", "分段视频总结", "全文逐字稿（必须完整输出）")


def normalize(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    # Ignore formatting and ordinary punctuation, but preserve percentages,
    # signed quantities and decimal points between digits.
    text = re.sub(r"(?<=\d)\s*[-–—−]\s*(?=\d)", "−", text)
    text = re.sub(r"(?<![A-Za-z0-9])[-–−](?=\s*\d)", "−", text)
    text = re.sub(r"(?<=\d)\.(?=\d)", "．", text)
    return "".join(ch for ch in text if ch.isalnum() or ch in "%‰‱+−．")


def extract_transcript(markdown):
    lines = markdown.strip().splitlines()
    if not lines or not re.fullmatch(r"##\s+\S.*", lines[0]):
        raise ValueError("第一行须为“## 视频标题”")
    positions = []
    for name in SECTIONS:
        hits = [i for i, line in enumerate(lines) if line.strip() == f"**{name}**"]
        if len(hits) != 1:
            raise ValueError(f"栏目“{name}”须且仅须出现一次")
        positions.append(hits[0])
    if sorted(positions) != positions:
        raise ValueError("五个栏目顺序不符")
    positions.append(len(lines))
    for name, start, end in zip(SECTIONS, positions, positions[1:]):
        if not any(line.strip() for line in lines[start + 1:end]):
            raise ValueError(f"栏目“{name}”为空")
    return "\n".join(lines[positions[-2] + 1:])


def source_blocks(result, revisions):
    transcript = result.get("transcript", {})
    if "error" in result or not transcript.get("segments"):
        raise ValueError("处理结果没有完整的 transcript.segments")
    segments = transcript["segments"]
    raw_lang = str(transcript.get("language") or "").lower().strip()
    if raw_lang.startswith("ai-"):
        raw_lang = raw_lang[3:]
    language = raw_lang.split("-")[0]
    needs_translation = bool(language and language not in ("zh", "cmn", "yue", "zho", "chi", "auto"))
    by_start = {}
    last = 0
    if not isinstance(revisions, list):
        raise ValueError("复核文件须为 JSON 数组")
    for entry in revisions:
        if not isinstance(entry, dict):
            raise ValueError("复核文件中的每项须为对象")
        start, end, text = entry.get("start"), entry.get("end"), entry.get("text")
        if (type(start) is not int or type(end) is not int or not isinstance(text, str)
                or not 1 <= start <= end <= len(segments) or start <= last
                or end - start >= 20 or not normalize(text)):
            raise ValueError("复核范围须按顺序、互不重叠，每项覆盖 1–20 段并有非空正文")
        if needs_translation and start != last + 1:
            raise ValueError(f"翻译缺少源段 {last + 1}")
        by_start[start] = (end, text)
        last = end
    if needs_translation and last != len(segments):
        raise ValueError(f"翻译缺少源段 {last + 1}，请用 --revisions 登记对应译文")

    index = 1
    while index <= len(segments):
        end, text = by_start.get(index, (index, segments[index - 1]["text"]))
        yield index, end, segments[index - 1].get("start"), normalize(text)
        index = end + 1


def verify(result, markdown, revisions=None):
    actual = normalize(extract_transcript(markdown))
    blocks = list(source_blocks(result, [] if revisions is None else revisions))
    expected = "".join(block[-1] for block in blocks)
    if not expected or not actual:
        raise ValueError("逐字稿正文为空")
    if actual != expected:
        offset = next((i for i, (a, b) in enumerate(zip(actual, expected)) if a != b),
                      min(len(actual), len(expected)))
        if offset == len(expected):
            raise ValueError("逐字稿末尾多出未登记内容；交付备注放在正文之外")
        ends = []
        for block in blocks:
            ends.append((ends[-1] if ends else 0) + len(block[-1]))
        start, end, time, _ = blocks[bisect.bisect_right(ends, offset)]
        label = f"第 {start} 段" if start == end else f"第 {start}–{end} 段"
        if time is not None:
            label += f"（{time}s 起）"
        raise ValueError(f"逐字稿首次与来源不符：{label}。核对漏段、顺序或未登记的有意修正")
    return {"ok": True, "source_segments": blocks[-1][1], "checked_blocks": len(blocks),
            "revised_blocks": len(revisions or []), "normalized_characters": len(expected)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result", type=Path, help="video_processor.py 的完整 JSON 结果")
    parser.add_argument("summary", type=Path, help="待交付 Markdown")
    parser.add_argument("--revisions", type=Path, help="有意修正或逐段翻译的 JSON 映射")
    args = parser.parse_args()
    try:
        result = json.loads(args.result.read_text(encoding="utf-8"))
        markdown = args.summary.read_text(encoding="utf-8")
        revisions = json.loads(args.revisions.read_text(encoding="utf-8")) if args.revisions else None
        outcome = verify(result, markdown, revisions)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        outcome = {"ok": False, "error": str(exc)}
    print(json.dumps(outcome, ensure_ascii=False))
    return 0 if outcome["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
