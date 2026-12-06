#!/usr/bin/env python3
"""Convert an SRT into the clean 3-column pure-description working CSV (optionally excluding dialogue)."""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    SCRIPT_HEADERS,
    Subtitle,
    identity,
    load_srt,
    ms_to_srt,
    ms_to_timecode,
    write_csv_rows,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_srt", type=Path, help="输入 SRT 文件（只读）")
    parser.add_argument("-o", "--output-csv", type=Path, required=True, help="输出三列纯口述工作表 CSV")
    parser.add_argument(
        "--exclude-dialogue-srt",
        type=Path,
        help="从混合 SRT 中剔除对白字幕，仅提取纯画面口述轨（推荐用于双轨分离）",
    )
    parser.add_argument("--overwrite", action="store_true", help="允许覆盖已存在的输出 CSV")
    args = parser.parse_args()

    if args.output_csv.exists() and not args.overwrite:
        print(f"error: 输出文件已存在，不会覆盖（如需覆盖请加 --overwrite）：{args.output_csv}", file=sys.stderr)
        return 1

    try:
        items: list[Subtitle] = load_srt(args.input_srt, "输入 SRT")
        excluded = 0
        if args.exclude_dialogue_srt is not None:
            dialogue_items = load_srt(args.exclude_dialogue_srt, "对白 SRT")
            rem = Counter(identity(d) for d in dialogue_items)
            filtered: list[Subtitle] = []
            for sub in items:
                key = identity(sub)
                if rem[key] > 0:
                    rem[key] -= 1
                    excluded += 1
                else:
                    filtered.append(sub)
            items = filtered
    except (OSError, UnicodeError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    items.sort(key=lambda item: (item.start_ms, item.end_ms))

    warnings: list[str] = []
    for index, (prev, curr) in enumerate(zip(items, items[1:]), 1):
        if curr.start_ms < prev.end_ms:
            warnings.append(
                f"第 {index} 条与第 {index + 1} 条时间重叠："
                f"{ms_to_srt(prev.start_ms)}--{ms_to_srt(prev.end_ms)} / "
                f"{ms_to_srt(curr.start_ms)}--{ms_to_srt(curr.end_ms)}"
            )

    rows = [
        [ms_to_timecode(sub.start_ms), ms_to_timecode(sub.end_ms), sub.text]
        for sub in items
    ]
    try:
        write_csv_rows(args.output_csv, SCRIPT_HEADERS, rows)
    except OSError as error:
        print(f"error: 写入 CSV 失败：{error}", file=sys.stderr)
        return 1

    for warn in warnings[:20]:
        print(f"warning: {warn}", file=sys.stderr)
    if len(warnings) > 20:
        print(f"warning: 共有 {len(warnings)} 处时间重叠（仅显示前 20 处）", file=sys.stderr)

    print(f"WRITTEN={args.output_csv}")
    print(f"TOTAL_ROWS={len(rows)}")
    if args.exclude_dialogue_srt is not None:
        print(f"EXCLUDED_DIALOGUE_ROWS={excluded}")
    print(f"OVERLAP_WARNINGS={len(warnings)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
