#!/usr/bin/env python3
"""Audio peak radar (locate non-dialogue sound events) and short A/V clip extractor via ffmpeg."""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _evidence import cache_key, remember, reuse
from _common import Subtitle, load_srt, ms_to_timecode, timecode_to_ms, work_dir  # noqa: E402

# 这些文件名只装声音。漏写 --audio-only 时也不能把画面或别的编码装进去：AI 服务器会当成坏文件拒收
AUDIO_SUFFIXES = (".wav", ".mp3", ".m4a", ".aac", ".opus", ".ogg", ".flac")

PTS_TIME_RE = re.compile(r"pts_time:([0-9.]+)")
RMS_RE = re.compile(r"lavfi\.astats\.Overall\.RMS_level=([\-0-9.]+)")
PEAK_RE = re.compile(r"lavfi\.astats\.Overall\.Peak_level=([\-0-9.]+)")


def require_ffmpeg() -> str | None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        print("error: 找不到 ffmpeg；请先安装 FFmpeg 并加入 PATH", file=sys.stderr)
    return ffmpeg


def in_dialogue(t_ms: int, dialogue: list[Subtitle]) -> bool:
    return any(sub.start_ms <= t_ms <= sub.end_ms for sub in dialogue)


def cmd_peaks(args: argparse.Namespace) -> int:
    ffmpeg = require_ffmpeg()
    if ffmpeg is None:
        return 1
    try:
        media_file = args.media_file.expanduser().resolve(strict=True)
        if not media_file.is_file():
            raise ValueError(f"原片不是文件：{media_file}")
        start_ms = timecode_to_ms(args.start) if args.start else 0
        end_ms = timecode_to_ms(args.end) if args.end else None
        if end_ms is not None and end_ms <= start_ms:
            raise ValueError("--end 必须晚于 --start")
        dialogue = load_srt(args.dialogue_srt, "对白字幕") if args.dialogue_srt else []
    except (OSError, UnicodeError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    # 按约 250ms 窗口采样音量峰值，供定位撞击、碎裂、叫声、口哨等显著非对白音效
    command = [ffmpeg, "-v", "info"]
    if start_ms > 0:
        command.extend(["-ss", ms_to_timecode(start_ms)])
    if end_ms is not None:
        command.extend(["-to", ms_to_timecode(end_ms)])
    command.extend(
        [
            "-i",
            str(media_file),
            "-vn",
            "-af",
            "asetnsamples=n=11025:p=0,astats=metadata=1:reset=1,ametadata=print:file=-",
            "-f",
            "null",
            "-",
        ]
    )
    completed = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode:
        print(f"error: ffmpeg 音频分析失败：{completed.stderr.strip()[:400]}", file=sys.stderr)
        return completed.returncode

    raw_hits: list[tuple[int, float]] = []
    current_pts: float | None = None
    for line in completed.stdout.splitlines():
        m_pts = PTS_TIME_RE.search(line)
        if m_pts:
            current_pts = float(m_pts.group(1))
            continue
        m_val = PEAK_RE.search(line) if args.metric == "peak" else RMS_RE.search(line)
        if m_val and current_pts is not None:
            try:
                db = float(m_val.group(1))
            except ValueError:
                continue
            if db >= args.threshold_db:
                abs_ms = start_ms + int(round(current_pts * 1000))
                if not (dialogue and in_dialogue(abs_ms, dialogue)):
                    raw_hits.append((abs_ms, db))

    # 合并间隔 <= merge_gap_ms 的相邻峰值成事件区间
    events: list[tuple[int, int, float]] = []
    for t_ms, db in raw_hits:
        if events and t_ms - events[-1][1] <= args.merge_gap_ms:
            s, _e, max_db = events[-1]
            events[-1] = (s, t_ms + 250, max(max_db, db))
        else:
            events.append((t_ms, t_ms + 250, db))

    print(f"# 非对白原声尖峰雷达（metric={args.metric}, 阈值>={args.threshold_db} dB）")
    print(f"- 原片：{media_file}")
    print(f"- 检出显著声响事件：{len(events)} 处（请结合画面回查是否需要补足声画因果）")
    print()
    for idx, (s, e, max_db) in enumerate(events[: args.limit], 1):
        print(f"- PEAK_{idx:04d} [{ms_to_timecode(s)} --> {ms_to_timecode(e)}] 峰值 {max_db:.1f} dB")
    if len(events) > args.limit:
        print(f"- （其余 {len(events) - args.limit} 处已省略，可用 --limit 调大或缩小时间段）")
    return 0


def cmd_clip(args: argparse.Namespace) -> int:
    ffmpeg = require_ffmpeg()
    if ffmpeg is None:
        return 1
    try:
        media_file = args.media_file.expanduser().resolve(strict=True)
        if not media_file.is_file():
            raise ValueError(f"原片不是文件：{media_file}")
        start_ms = timecode_to_ms(args.start)
        end_ms = timecode_to_ms(args.end)
        if end_ms <= start_ms:
            raise ValueError("--end 必须晚于 --start")
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    duration_sec = (end_ms - start_ms) / 1000.0
    if args.max_seconds > 0 and duration_sec > args.max_seconds:
        print(
            f"error: 切片时长 {duration_sec:.1f}s 超过 --max-seconds {args.max_seconds:g}s 保护上限；"
            "请缩小时间段以节省流量与 Token，或显式调大 --max-seconds（设 0 关闭保护）",
            file=sys.stderr,
        )
        return 1

    if args.max_width < 0:
        print("error: --max-width 不能为负数", file=sys.stderr)
        return 1
    if args.channels not in (1, 2):
        print("error: --channels 仅支持 1 或 2", file=sys.stderr)
        return 1

    native_fps = args.fps.strip().lower() == "native"
    fps_value: float | None = None
    if not native_fps:
        try:
            fps_value = float(args.fps)
            if fps_value <= 0:
                raise ValueError
        except ValueError:
            print("error: --fps 必须是正数或 native", file=sys.stderr)
            return 1

    args.output.parent.mkdir(parents=True, exist_ok=True)
    command = [
        ffmpeg,
        "-y",
        "-v",
        "error",
        "-ss",
        ms_to_timecode(start_ms),
        "-to",
        ms_to_timecode(end_ms),
        "-i",
        str(media_file),
    ]
    suffix = args.output.suffix.lower()
    if suffix in AUDIO_SUFFIXES:
        args.audio_only = True
    channels = 2 if args.full_quality else args.channels
    audio_bitrate = "96k" if args.full_quality else args.audio_bitrate

    if args.audio_only:
        command.extend(["-vn", "-ac", str(channels)])
        if suffix == ".wav":
            if not args.full_quality:
                command.extend(["-ar", "16000"])
            command.extend(["-c:a", "pcm_s16le"])
        elif suffix == ".mp3":
            command.extend(["-c:a", "libmp3lame", "-b:a", audio_bitrate])
        elif suffix in (".m4a", ".aac"):
            command.extend(["-c:a", "aac", "-b:a", audio_bitrate])
        elif suffix in (".opus", ".ogg"):
            command.extend(["-c:a", "libopus", "-b:a", audio_bitrate])
        elif suffix == ".flac":
            command.extend(["-c:a", "flac"])
        else:
            command.extend(["-b:a", audio_bitrate])
    else:
        if not args.full_quality:
            vfilters: list[str] = []
            if args.max_width > 0:
                vfilters.append(f"scale='trunc(min({args.max_width},iw)/2)*2':-2")
            if not native_fps and fps_value is not None:
                vfilters.append(f"fps={fps_value:g}")
            if vfilters:
                command.extend(["-vf", ",".join(vfilters)])
            crf = str(args.crf)
        else:
            crf = "24"
        command.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                crf,
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-c:a",
                "aac",
                "-ac",
                str(channels),
                "-b:a",
                audio_bitrate,
            ]
        )
    if args.output.resolve() == media_file or args.output.is_symlink():
        print("error: 不能覆盖原片或写入链接", file=sys.stderr)
        return 1
    try:
        options = {"clip": command[1:], "suffix": suffix, "mode": "clip-v1"}
        key = cache_key(media_file, ffmpeg, options)
        cached = not args.refresh and reuse(args.output, key) is not None
        if not cached:
            with work_dir(args.output.parent) as tmp:
                target = Path(tmp) / ("clip" + suffix)
                result = subprocess.run(command + [str(target)], capture_output=True)
                if result.returncode or not target.is_file() or not target.stat().st_size:
                    raise ValueError(result.stderr[-600:].decode("utf-8", errors="replace") or "切片为空")
                if key != cache_key(media_file, ffmpeg, options):
                    raise ValueError("切片期间原片发生变化")
                target.replace(args.output)
            remember(args.output, key, [args.output], {})
        print("CACHE=HIT" if cached else "CACHE=MISS")
    except (OSError, ValueError) as error:
        print(f"error: 切片提取失败：{error}", file=sys.stderr)
        return 1

    size_bytes = args.output.stat().st_size if args.output.is_file() else 0
    print(f"CLIP={args.output}")
    print(f"RANGE={ms_to_timecode(start_ms)} --> {ms_to_timecode(end_ms)} ({duration_sec:.3f}s)")
    print(f"AUDIO_ONLY={1 if args.audio_only else 0}")
    print(f"PROFILE={'full-quality' if args.full_quality else 'ai-review-slim'}")
    print(f"SIZE_BYTES={size_bytes}")
    print(f"SIZE_KB={size_bytes / 1024:.1f}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_peaks = sub.add_parser("peaks", help="扫描非对白区间内的显著音量尖峰（定位撞击/叫声/碎裂声）")
    p_peaks.add_argument("media_file", type=Path)
    p_peaks.add_argument("--start", help="起始时间 HH:MM:SS.mmm")
    p_peaks.add_argument("--end", help="结束时间 HH:MM:SS.mmm")
    p_peaks.add_argument("--dialogue-srt", type=Path, help="对白字幕（用于跳过对白区间）")
    p_peaks.add_argument("--metric", choices=("rms", "peak"), default="peak")
    p_peaks.add_argument("--threshold-db", type=float, default=-14.0, help="触发阈值 dB（默认 -14.0）")
    p_peaks.add_argument("--merge-gap-ms", type=int, default=600, help="相邻峰值合并间隔毫秒（默认 600）")
    p_peaks.add_argument("--limit", type=int, default=60, help="最多显示事件数（默认 60）")
    p_peaks.set_defaults(func=cmd_peaks)

    p_clip = sub.add_parser("clip", help="提取低体积带原声小视频或纯音频切片供真实看听核验")
    p_clip.add_argument("media_file", type=Path)
    p_clip.add_argument("--start", required=True, help="起始时间 HH:MM:SS.mmm")
    p_clip.add_argument("--end", required=True, help="结束时间 HH:MM:SS.mmm")
    p_clip.add_argument("-o", "--output", type=Path, required=True, help="输出切片路径（推荐 .mp4 / .m4a / .mp3）")
    p_clip.add_argument("--audio-only", action="store_true", help="仅提取音频（默认单声道低码率，大幅省流量与 Token）；输出为 .m4a / .mp3 / .wav 等音频文件名时自动启用")
    p_clip.add_argument("--max-width", type=int, default=480, help="视频最大宽度像素，仅缩小不放大（默认 480；0 表示不缩放）")
    p_clip.add_argument("--fps", default="2", help="视频帧率（默认 2，动作戏可设 4 或 native）")
    p_clip.add_argument("--crf", type=int, default=30, help="H.264 压缩质量 CRF（默认 30，数值越大体积越小）")
    p_clip.add_argument("--audio-bitrate", default="32k", help="音频码率（默认 32k）")
    p_clip.add_argument("--channels", type=int, default=1, help="声道数（默认 1 单声道；核验左右方位可设 2）")
    p_clip.add_argument("--max-seconds", type=float, default=120.0, help="单次切片最大时长保护秒数（默认 120；0 表示关闭）")
    p_clip.add_argument("--full-quality", action="store_true", help="保留原分辨率与原帧率（仅用于极短精查片段）")
    p_clip.add_argument("--refresh", action="store_true", help="忽略缓存重新提取")
    p_clip.set_defaults(func=cmd_clip)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
