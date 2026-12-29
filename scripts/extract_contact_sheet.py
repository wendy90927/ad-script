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
from _common import ms_to_timecode, timecode_to_ms, work_dir  # noqa: E402


MIN_TILE_WIDTH = 220
MAX_SHEET_WIDTH = 1600


def resolve_tile_width(requested: int, columns: int) -> tuple[int, str | None]:
    """兼顾清晰度与视觉 Token：单格保底 220px，同时将多列总览表整图宽度控制在 1600px 以内。"""
    tile_width = requested
    note: str | None = None
    if tile_width < MIN_TILE_WIDTH:
        tile_width = MIN_TILE_WIDTH
        note = f"note: --tile-width {requested} 过小易漏看表情与细节，已自动提升至 {MIN_TILE_WIDTH}px"
    if columns > 0 and tile_width * columns > MAX_SHEET_WIDTH:
        capped = max(MIN_TILE_WIDTH, (MAX_SHEET_WIDTH // columns) // 2 * 2)
        if capped < tile_width:
            tile_width = capped
            note = (
                f"note: {columns} 列按 {requested}px 拼接总宽超过 {MAX_SHEET_WIDTH}px，"
                f"已自动收紧至 {tile_width}px/格（总宽约 {tile_width * columns}px）以控住图片 Token；"
                "若需局部特写更高清请减少 --columns 至 2–4 列"
            )
    return tile_width, note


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
        help="抽帧速率（adaptive 自适应分页，2、4 定频，native 原帧率；默认 2）",
    )
    parser.add_argument("--columns", type=int, default=4, help="每行拼图列数（默认 4）")
    parser.add_argument("--tile-width", type=int, help="每格宽度（自适应默认 320，定频和 native 默认 360；小字可设 480/640）")
    parser.add_argument("--quality", type=int, default=6, help="JPEG 压缩质量 2-31（默认 6，数值越大体积越小，仅对 .jpg/.jpeg 生效）")
    parser.add_argument("--max-frames", type=int, default=64, help="单张联系表最大帧数保护（默认 64）")
    parser.add_argument("--refresh", action="store_true", help="强制重新生成自适应联系表")
    parser.add_argument("--density", choices=("overview", "full"), default="overview",
                        help="自适应选帧密度：overview 通看用（默认），full 细看一小段用")
    parser.add_argument("--thin-motion", action="store_true", help="仅自适应 full 密度：保守合并相近的运动中间帧")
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

    adaptive = args.fps.strip().lower() == "adaptive"
    if args.tile_width is None:
        args.tile_width = 320 if adaptive else 360
    if args.columns <= 0 or args.tile_width <= 0 or args.max_frames <= 0:
        print("error: --columns、--tile-width 和 --max-frames 必须大于 0", file=sys.stderr)
        return 1
    tile_width, tile_note = resolve_tile_width(args.tile_width, args.columns)
    if tile_note:
        print(tile_note, file=sys.stderr)
    if not (2 <= args.quality <= 31):
        print("error: --quality 必须在 2 到 31 之间", file=sys.stderr)
        return 1

    native_mode = args.fps.strip().lower() == "native"
    fps_value: float | None = None
    if args.thin_motion and not (adaptive and args.density == "full"):
        parser.error("--thin-motion 仅适用于 --fps adaptive --density full")
    if not native_mode and not adaptive:
        try:
            fps_value = float(args.fps)
            if not math.isfinite(fps_value) or fps_value <= 0:
                raise ValueError
        except ValueError:
            print("error: --fps 必须是正数、native（原帧率）或 adaptive（自适应选帧）", file=sys.stderr)
            return 1

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        print("error: 找不到 ffmpeg；请先安装 FFmpeg 并加入 PATH", file=sys.stderr)
        return 1

    duration_sec = (end_ms - start_ms) / 1000.0
    if adaptive:
        est_frames = 1  # Actual page layout is determined after scanning.
    elif native_mode:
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
    filters.append(f"scale={tile_width}:-2")

    font_expr = detect_fontfile()
    font_arg = f"fontfile='{font_expr}':" if font_expr else ""
    fontsize = 16 if tile_width <= 380 else 20
    # pts 为当前段内相对秒数，加上 start_sec 即原片精确时间（秒.毫秒）
    drawtext = (
        f"drawtext={font_arg}"
        f"text='#%{{n}}  %{{pts\\:hms\\:{start_sec:.3f}}}':"
        f"x=8:y=8:fontsize={fontsize}:fontcolor=white:box=1:boxcolor=black@0.65:boxborderw=4"
    )
    if adaptive:
        from _adaptive import extract
        try:
            extract(ffmpeg, media_file, start_ms, end_ms, args.output, tile_width, args.columns,
                    args.quality, args.max_frames, drawtext, args.refresh, args.thin_motion, args.density)
        except (OSError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        return 0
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
    from _adaptive import previous_pages, remove_obsolete_pages
    from _evidence import manifest
    if args.output.resolve() == media_file:
        parser.error("联系表不能覆盖原片")
    try:
        old = previous_pages(args.output)
        with work_dir(args.output.parent) as tmp:
            staged = Path(tmp) / ("sheet" + suffix)
            completed = subprocess.run(command + [str(staged)], capture_output=True, text=True,
                                       encoding="utf-8", errors="replace")
            if completed.returncode or not staged.is_file() or not staged.stat().st_size:
                print(f"error: {completed.stderr.strip() or '未生成有效画面'}", file=sys.stderr)
                return 1
            staged.replace(args.output)
        if old:
            remove_obsolete_pages(old, [args.output])
            manifest(args.output).unlink(missing_ok=True)
    except OSError as error:
        print(f"error: 联系表写入失败：{error}", file=sys.stderr)
        return 1

    size_bytes = args.output.stat().st_size if args.output.is_file() else 0
    print(f"CONTACT_SHEET={args.output}")
    print(f"RANGE={ms_to_timecode(start_ms)} --> {ms_to_timecode(end_ms)} ({duration_sec:.3f}s)")
    print(f"FPS={args.fps}")
    print(f"GRID={args.columns}x{rows}")
    print(f"TILE_WIDTH={tile_width}")
    print(f"SIZE_BYTES={size_bytes}")
    print(f"SIZE_KB={size_bytes / 1024:.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
