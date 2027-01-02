#!/usr/bin/env python3
"""Generate a no-dialogue slot map (with surrounding dialogue context) and flag ultra-short subtitles."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    DEFAULT_SHORT_DIALOGUE_MS,
    Subtitle,
    load_project_config,
    load_srt,
    merge_dialogue_tracks,
    ms_to_timecode,
    resolve_project_path,
    timecode_to_ms,
    write_csv_rows,
    Layout,
)


def slot_pacing_hint(duration_ms: int) -> str:
    if duration_ms < 1800:
        return "短窗·抓核心动作"
    if duration_ms < 3500:
        return "常规·先交代场景和关键动作"
    return "长窗·按拍分段或留白"


def compute_slots(
    dialogue: list[Subtitle], program_end: int, min_slot_ms: int
) -> list[tuple[int, int, str, str]]:
    ordered = sorted(dialogue, key=lambda d: (d.start_ms, d.end_ms))
    slots: list[tuple[int, int, str, str]] = []
    cursor = 0
    prev_text = "（片头）"
    for sub in ordered:
        if sub.start_ms >= program_end:
            break
        start = max(0, sub.start_ms)
        end = min(program_end, sub.end_ms)
        if start - cursor >= min_slot_ms:
            next_text = sub.text.replace("\n", " / ")
            slots.append((cursor, start, prev_text, next_text))
        if end >= cursor:
            cursor = end
            prev_text = sub.text.replace("\n", " / ")
    if program_end - cursor >= min_slot_ms:
        slots.append((cursor, program_end, prev_text, "（节目终点）"))
    return slots


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", type=Path, help="项目目录（自动读取项目配置）")
    parser.add_argument("--dialogue-srt", type=Path, help="校对字幕 SRT")
    parser.add_argument("--program-end", help="节目硬终点 HH:MM:SS.mmm")
    parser.add_argument("--start", help="只显示片段起点之后的空档和对白")
    parser.add_argument("--end", help="只显示片段终点之前的空档和对白")
    parser.add_argument("--brief", action="store_true", help="按时序列出本段对白与空档，避免重复台词")
    parser.add_argument("--min-slot-ms", type=int, default=800, help="纳入空档地图的最短空档毫秒（默认 800）")
    parser.add_argument("--short-dialogue-ms", type=int, default=DEFAULT_SHORT_DIALOGUE_MS)
    parser.add_argument("--format", choices=("md", "csv"), default="md", help="输出格式（默认 md）")
    parser.add_argument("-o", "--output", type=Path, help="写入文件（省略时打印到标准输出）")
    args = parser.parse_args()

    dialogue_srt = args.dialogue_srt
    export_dialogue_srt: Path | None = None
    program_end_str = args.program_end
    if args.project_dir is not None:
        try:
            config = load_project_config(Layout(args.project_dir).config)
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        root = args.project_dir.expanduser().resolve(strict=False)
        if dialogue_srt is None and config.get("dialogue_srt"):
            dialogue_srt = resolve_project_path(root, str(config["dialogue_srt"]))
        if config.get("export_dialogue_srt"):
            export_dialogue_srt = resolve_project_path(root, str(config["export_dialogue_srt"]))
        if program_end_str is None:
            program_end_str = config.get("program_end")

    if not program_end_str:
        print("error: 缺少节目终点 --program-end", file=sys.stderr)
        return 1
    try:
        program_end = timecode_to_ms(str(program_end_str))
        if program_end <= 0:
            raise ValueError("节目终点必须大于 00:00:00.000")
        base_dialogue = load_srt(dialogue_srt, "对白字幕") if dialogue_srt else None
        extra_dialogue = (
            load_srt(export_dialogue_srt, "外文对白字幕", allow_empty=True)
            if export_dialogue_srt is not None
            else None
        )
        dialogue = merge_dialogue_tracks(base_dialogue, extra_dialogue) or []
    except (OSError, UnicodeError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    try:
        start = timecode_to_ms(args.start) if args.start else 0
        stop = timecode_to_ms(args.end) if args.end else program_end
        if not 0 <= start < stop <= program_end:
            raise ValueError("片段须位于节目时间内")
    except ValueError as error:
        parser.error(str(error))
    dialogue = [d for d in dialogue if d.start_ms < stop and d.end_ms > start]
    slots = compute_slots(dialogue, stop, max(1, args.min_slot_ms))
    slots = [(max(start, s), e, prev, nxt) for s, e, prev, nxt in slots
             if e - max(start, s) >= max(1, args.min_slot_ms)]
    if args.brief:
        if args.output or args.format == "csv":
            parser.error("--brief 仅用于输出当前片段到终端，不与文件输出或 CSV 格式并用")
        if not dialogue_srt:
            print("未提供完整对白轨，空档仅为待核区间")
        events = [(d.start_ms, d.end_ms, d.text.replace(chr(10), " / ")) for d in dialogue]
        events.extend((s, e, "空档") for s, e, _, _ in slots)
        for s, e, label in sorted(events):
            print(f"{ms_to_timecode(s)}--{ms_to_timecode(e)} {label}")
        return 0
    short_subs = [d for d in dialogue if (d.end_ms - d.start_ms) < args.short_dialogue_ms]

    if args.format == "csv":
        headers = ["空档序号", "空档开始", "空档结束", "可用时长秒", "篇幅提示", "前一句对白", "后一句对白"]
        rows = [
            [
                f"SLOT_{idx:04d}",
                ms_to_timecode(s),
                ms_to_timecode(e),
                f"{(e - s) / 1000:.3f}",
                slot_pacing_hint(e - s),
                prev_t,
                next_t,
            ]
            for idx, (s, e, prev_t, next_t) in enumerate(slots, 1)
        ]
        if args.output:
            write_csv_rows(args.output, headers, rows)
            print(f"SLOT_MAP={args.output}")
            print(f"SLOTS={len(rows)}")
            print(f"SHORT_DIALOGUES={len(short_subs)}")
        else:
            print(",".join(headers))
            for row in rows:
                print(",".join(str(cell).replace(",", "，") for cell in row))
        return 0

    lines = [
        "# 无对白空档地图",
        "",
        f"- 节目终点：`{ms_to_timecode(program_end)}`",
        f"- 对白条目：{len(dialogue)} 条 | 可用空档（>={args.min_slot_ms}ms）：{len(slots)} 处",
        "",
        "| 序号 | 空档起止 | 时长 | 篇幅提示 | 前一句对白 | 后一句对白 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for idx, (s, e, prev_t, next_t) in enumerate(slots, 1):
        p_clean = prev_t.replace("|", "｜")[:24]
        n_clean = next_t.replace("|", "｜")[:24]
        lines.append(
            f"| {idx:03d} | `{ms_to_timecode(s)}` – `{ms_to_timecode(e)}` | {(e - s) / 1000:.2f}s | "
            f"{slot_pacing_hint(e - s)} | {p_clean} | {n_clean} |"
        )

    lines.extend(["", f"## 极短对白字幕提醒（<{args.short_dialogue_ms}ms，防一闪而过漏读，共 {len(short_subs)} 条）", ""])
    if not short_subs:
        lines.append("- 无")
    else:
        for d in short_subs:
            lines.append(
                f"- `{ms_to_timecode(d.start_ms)}` – `{ms_to_timecode(d.end_ms)}` "
                f"({d.end_ms - d.start_ms}ms): {d.text.replace(chr(10), ' / ')}"
            )
    content = "\n".join(lines) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(content, encoding="utf-8", newline="\n")
        print(f"SLOT_MAP={args.output}")
        print(f"SLOTS={len(slots)}")
        print(f"SHORT_DIALOGUES={len(short_subs)}")
    else:
        print(content, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
