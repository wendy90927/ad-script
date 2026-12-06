#!/usr/bin/env python3
"""Inspect a local media file with ffprobe and print a concise summary or raw UTF-8 JSON."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import ms_to_timecode  # noqa: E402


def parse_fps(raw: str | None) -> str:
    if not raw or raw == "0/0":
        return "未知"
    if "/" in raw:
        num_text, den_text = raw.split("/", 1)
        try:
            num, den = float(num_text), float(den_text)
            if den > 0:
                return f"{num / den:.3f} fps ({raw})"
        except ValueError:
            pass
    return raw


def format_summary(media_file: Path, payload: dict) -> str:
    fmt = payload.get("format") or {}
    streams = payload.get("streams") or []
    duration_sec = float(fmt.get("duration") or 0.0)
    duration_ms = max(0, int(round(duration_sec * 1000)))
    lines = [
        f"文件：{media_file}",
        f"格式：{fmt.get('format_long_name') or fmt.get('format_name') or '未知'}",
        f"总时长：{ms_to_timecode(duration_ms)}（{duration_sec:.3f} 秒）",
    ]
    videos = [s for s in streams if s.get("codec_type") == "video"]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    subtitles = [s for s in streams if s.get("codec_type") == "subtitle"]

    lines.append(f"视频流（{len(videos)}）：")
    for s in videos:
        fps = parse_fps(s.get("avg_frame_rate") or s.get("r_frame_rate"))
        lines.append(
            f"  - #{s.get('index')} {s.get('codec_name', '未知')} "
            f"{s.get('width', '?')}x{s.get('height', '?')} | {fps}"
        )
    lines.append(f"音频流（{len(audios)}）：")
    for s in audios:
        tags = s.get("tags") or {}
        lang = tags.get("language") or "未标语言"
        title = tags.get("title") or ""
        extra = f" ({title})" if title else ""
        lines.append(
            f"  - #{s.get('index')} {s.get('codec_name', '未知')} "
            f"{s.get('channels', '?')}ch {s.get('sample_rate', '?')}Hz | {lang}{extra}"
        )
    lines.append(f"内嵌字幕流（{len(subtitles)}）：")
    if not subtitles:
        lines.append("  - 无")
    for s in subtitles:
        tags = s.get("tags") or {}
        lang = tags.get("language") or "未标语言"
        title = tags.get("title") or ""
        extra = f" ({title})" if title else ""
        lines.append(
            f"  - #{s.get('index')} {s.get('codec_name', '未知')} | {lang}{extra}"
        )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("media_file", type=Path)
    parser.add_argument("--raw", action="store_true", help="输出原始完整 ffprobe JSON")
    args = parser.parse_args()

    try:
        media_file = args.media_file.expanduser().resolve(strict=True)
    except OSError as error:
        print(f"error: 找不到原片：{args.media_file}（{error}）", file=sys.stderr)
        return 1
    if not media_file.is_file():
        print(f"error: 原片不是文件：{media_file}", file=sys.stderr)
        return 1

    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        print("error: 找不到 ffprobe；请先安装 FFmpeg 并加入 PATH", file=sys.stderr)
        return 1

    command = [
        ffprobe,
        "-v",
        "error",
        "-show_streams",
        "-show_format",
        "-of",
        "json",
        str(media_file),
    ]
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as error:
        print(f"error: 无法运行 ffprobe：{error}", file=sys.stderr)
        return 1
    if completed.returncode:
        message = completed.stderr.strip() or "ffprobe 未返回错误详情"
        print(f"error: ffprobe 读取失败：{message}", file=sys.stderr)
        return completed.returncode

    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        print(f"error: ffprobe 返回了无效 JSON：{error}", file=sys.stderr)
        return 1

    if args.raw:
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        print(format_summary(media_file, payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
