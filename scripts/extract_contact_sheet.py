#!/usr/bin/env python3
"""Extract a timestamped contact sheet from a local media segment using ffmpeg."""

from __future__ import annotations

import argparse
import math
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import ms_to_timecode, timecode_to_ms  # noqa: E402


def detect_fontfile() -> str | None:
    candidates = [
        Path("C:/Windows/Fonts/arial.ttf"),
        Path("C:/Windows/Fonts/segoeui.ttf"),
        Path("C:/Windows/Fonts/consola.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            # Escape drive colon for ffmpeg drawtext filter syntax
            return str(candidate).replace("\\", "/").replace(":", r"\:")
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("media_file", type=Path, help="原片路径（只读）")
    parser.add_argument("--start", required=True, help="起始时间 HH:MM:SS.mmm")
    parser.add_argument("--end", required=True, help="结束时间 HH:MM:SS.mmm")
    parser.add_argument("-o", "--output", type=Path, required=True, help="输出联系表图片路径（如 .jpg / .png）")
    parser.add_argument(
        "--fps",
        default="2",
        help="抽帧速率（如 2、4，或 native 表示原帧率；默认 2）",
    )
    parser.add_argument("--columns", type=int, default=4, help="每行拼图列数（默认 4）")
    parser.add_argument("--tile-width", type=int, default=360, help="单帧缩放宽度像素（默认 360，看清小字可设 480/640）")
    parser.add_argument("--quality", type=int, default=6, help="JPEG 压缩质量 2-31（默认 6，数值越大体积越小，仅对 .jpg/.jpeg 生效）")
    parser.add_argument("--max-frames", type=int, default=64, help="单张联系表最大帧数保护（默认 64）")
    args = parser.parse_args()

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

    if args.columns <= 0 or args.tile_width <= 0 or args.max_frames <= 0:
        print("error: --columns、--tile-width 和 --max-frames 必须大于 0", file=sys.stderr)
        return 1
    if not (2 <= args.quality <= 31):
        print("error: --quality 必须在 2 到 31 之间", file=sys.stderr)
        return 1

    native_mode = args.fps.strip().lower() == "native"
    fps_value: float | None = None
    if not native_mode:
        try:
            fps_value = float(args.fps)
            if fps_value <= 0:
                raise ValueError
        except ValueError:
            print("error: --fps 必须是正数或 native", file=sys.stderr)
            return 1

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        print("error: 找不到 ffmpeg；请先安装 FFmpeg 并加入 PATH", file=sys.stderr)
        return 1

    duration_sec = (end_ms - start_ms) / 1000.0
    if native_mode:
        est_frames = min(args.max_frames, max(1, int(math.ceil(duration_sec * 30))))
    else:
        assert fps_value is not None
        est_frames = max(1, int(math.ceil(duration_sec * fps_value)))
        if est_frames > args.max_frames:
            print(
                f"error: 预计帧数约 {est_frames} 帧，超过 --max-frames {args.max_frames}；"
                "请缩短时间段、降低 --fps 或显式调大 --max-frames",
                file=sys.stderr,
            )
            return 1

    rows = max(1, int(math.ceil(est_frames / args.columns)))
    start_sec = start_ms / 1000.0

    # 构建滤镜链：抽帧 -> 缩放 -> 叠印原始绝对时间码与帧号 -> 拼成联系表
    filters: list[str] = []
    if not native_mode and fps_value is not None:
        filters.append(f"fps={fps_value:g}")
    filters.append(f"scale={args.tile_width}:-2")

    font_expr = detect_fontfile()
    font_arg = f"fontfile='{font_expr}':" if font_expr else ""
    fontsize = 16 if args.tile_width <= 380 else 20
    # pts 为当前段内相对秒数，加上 start_sec 即原片精确时间（秒.毫秒）
    drawtext = (
        f"drawtext={font_arg}"
        f"text='#%{{n}}  %{{pts\\:hms\\:{start_sec:.3f}}}':"
        f"x=8:y=8:fontsize={fontsize}:fontcolor=white:box=1:boxcolor=black@0.65:boxborderw=4"
    )
    filters.append(drawtext)
    filters.append(f"tile={args.columns}x{rows}")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    suffix = args.output.suffix.lower()
    if suffix == ".png":
        print("note: 建议优先使用 .jpg 输出联系表，可比 .png 节省约 5 倍上传流量", file=sys.stderr)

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
        "-vf",
        ",".join(filters),
        "-frames:v",
        "1",
    ]
    if suffix in (".jpg", ".jpeg"):
        command.extend(["-q:v", str(args.quality)])
    command.append(str(args.output))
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
        print(f"error: 无法运行 ffmpeg：{error}", file=sys.stderr)
        return 1
    if completed.returncode:
        message = completed.stderr.strip() or "ffmpeg 执行失败"
        print(f"error: {message}", file=sys.stderr)
        return completed.returncode

    size_bytes = args.output.stat().st_size if args.output.is_file() else 0
    print(f"CONTACT_SHEET={args.output}")
    print(f"RANGE={ms_to_timecode(start_ms)} --> {ms_to_timecode(end_ms)} ({duration_sec:.3f}s)")
    print(f"FPS={args.fps}")
    print(f"GRID={args.columns}x{rows}")
    print(f"TILE_WIDTH={args.tile_width}")
    print(f"SIZE_BYTES={size_bytes}")
    print(f"SIZE_KB={size_bytes / 1024:.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
