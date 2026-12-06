#!/usr/bin/env python3
"""Read-only linter for pure-description CSV or SRT: soft checklists without hard word-count caps."""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    DEFAULT_DIALOGUE_GUARD_MS,
    DEFAULT_SHORT_DIALOGUE_MS,
    DEFAULT_SHORT_WINDOW_MS,
    Entry,
    Subtitle,
    identity,
    load_project_config,
    load_srt,
    load_working_csv,
    ms_to_timecode,
    reading_units,
    resolve_project_path,
)

MIND_WORDS = [
    "似乎",
    "仿佛",
    "好像",
    "显然",
    "明显",
    "意识到",
    "决定",
    "打算",
    "想要",
    "试图",
    "为了",
    "心想",
    "以为",
    "认为",
    "觉得",
    "怀疑",
    "犹豫",
    "不禁",
    "忍不住",
    "终于",
    "竟然",
    "或许",
    "大概",
]

TRANSITION_AND_FRAME_WORDS = [
    "转到",
    "切到",
    "画面来到",
    "画面切",
    "镜头转向",
    "镜头切",
    "镜头拉",
    "镜头推",
    "回到",
    "与此同时",
    "片刻后",
    "随后",
    "跑出画面",
    "走出画面",
    "扔出画面",
    "退到画面外",
    "退出画面",
    "飞出画面",
]

PRONOUN_RE = re.compile(r"[他她它]")


def load_entries(path: Path) -> list[Entry]:
    if path.suffix.lower() == ".srt":
        subs = load_srt(path, "输入 SRT")
        return [
            Entry(
                idx,
                f"AD_{idx:04d}",
                ms_to_timecode(s.start_ms),
                ms_to_timecode(s.end_ms),
                s.start_ms,
                s.end_ms,
                s.end_ms - s.start_ms,
                s.text,
            )
            for idx, s in enumerate(subs, 1)
        ]
    entries, errors = load_working_csv(path)
    if errors:
        for err in errors:
            print(f"warning: 读取工作表存在结构问题：{err}", file=sys.stderr)
    return entries


def filter_descriptions(entries: list[Entry], dialogue: list[Subtitle] | None) -> list[Entry]:
    if dialogue is None:
        return entries
    rem = Counter(identity(item) for item in dialogue)
    result: list[Entry] = []
    for item in entries:
        key = identity(item)
        if rem[key] > 0:
            rem[key] -= 1
        else:
            result.append(item)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_file", nargs="?", type=Path, help="纯口述工作表 CSV 或 SRT")
    parser.add_argument("--project-dir", type=Path, help="项目目录（自动加载 草稿/项目配置.json）")
    parser.add_argument("--dialogue-srt", type=Path, help="核准对白字幕 SRT")
    parser.add_argument("--short-window-ms", type=int, default=DEFAULT_SHORT_WINDOW_MS)
    parser.add_argument("--short-dialogue-ms", type=int, default=DEFAULT_SHORT_DIALOGUE_MS)
    parser.add_argument("--dialogue-guard-ms", type=int, default=DEFAULT_DIALOGUE_GUARD_MS)
    parser.add_argument("--top-dense", type=int, default=15, help="列出语速密度最高的条目数（默认 15）")
    parser.add_argument("--names", help="可选：逗号分隔的角色称谓清单，输出点名时间索引")
    args = parser.parse_args()

    input_file = args.input_file
    dialogue_srt = args.dialogue_srt
    dialogue_guard_ms = args.dialogue_guard_ms

    if args.project_dir is not None:
        try:
            config = load_project_config(args.project_dir / "草稿" / "项目配置.json")
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        root = args.project_dir.expanduser().resolve(strict=False)
        if input_file is None and config.get("working_csv"):
            input_file = resolve_project_path(root, str(config["working_csv"]))
        if dialogue_srt is None and config.get("dialogue_srt"):
            dialogue_srt = resolve_project_path(root, str(config["dialogue_srt"]))
        if "dialogue_guard_ms" in config:
            dialogue_guard_ms = int(config["dialogue_guard_ms"])

    if input_file is None:
        print("error: 请提供输入 CSV/SRT 文件或 --project-dir", file=sys.stderr)
        return 1

    try:
        entries = load_entries(input_file)
        dialogue = load_srt(dialogue_srt, "对白字幕") if dialogue_srt else None
    except (OSError, UnicodeError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    descriptions = filter_descriptions(entries, dialogue)
    print("# 口述脚本自动体检清单（仅供人工试读与复核，绝不作删减核心信息的字数门槛）")
    print(f"- 文件：{input_file}")
    print(f"- 纯画面口述：{len(descriptions)} 条" + (f" | 核准对白轨：{len(dialogue)} 条" if dialogue else ""))
    print()

    # 1. 高风险心理／解释词
    mind_hits = [(item, [w for w in MIND_WORDS if w in item.text]) for item in descriptions]
    mind_hits = [(item, hits) for item, hits in mind_hits if hits]
    print(f"## 1. 高风险心理／解释措辞（{len(mind_hits)} 条）")
    for item, hits in mind_hits:
        print(f"- [{item.start_text}] 命中({','.join(hits)}): {item.text}")
    if not mind_hits:
        print("- 无")
    print()

    # 2. 转场套语与取景框措辞
    trans_hits = [(item, [w for w in TRANSITION_AND_FRAME_WORDS if w in item.text]) for item in descriptions]
    trans_hits = [(item, hits) for item, hits in trans_hits if hits]
    print(f"## 2. 转场套语与取景框措辞（{len(trans_hits)} 条）")
    for item, hits in trans_hits:
        print(f"- [{item.start_text}] 命中({','.join(hits)}): {item.text}")
    if not trans_hits:
        print("- 无")
    print()

    # 3. 中文他／她／它纯听歧义
    pronoun_multi: list[Entry] = []
    pronoun_streaks: list[Entry] = []
    streak = 0
    for item in descriptions:
        count = len(PRONOUN_RE.findall(item.text))
        if count >= 2:
            pronoun_multi.append(item)
        if count >= 1:
            streak += 1
            if streak >= 3:
                pronoun_streaks.append(item)
        else:
            streak = 0
    print(f"## 3. 中文“他／她／它”纯听歧义复核（同句多代词 {len(pronoun_multi)} 条，连续>=3条 {len(pronoun_streaks)} 条）")
    for item in pronoun_multi:
        print(f"- [同句多代词] [{item.start_text}]: {item.text}")
    for item in pronoun_streaks:
        print(f"- [连续代词>=3] [{item.start_text}]: {item.text}")
    if not pronoun_multi and not pronoun_streaks:
        print("- 无")
    print()

    # 4. 极短窗口与“可能语音轻压下句对白”软提醒（绝不逼删核心信息）
    short_hits = [item for item in descriptions if 0 < item.duration_ms < args.short_window_ms]
    print(f"## 4. 极短窗口预警（<{args.short_window_ms}ms，共 {len(short_hits)} 条；优先试听，切忌为缩字删主体/对象）")
    for item in short_hits:
        print(f"- [{item.start_text}] ({item.duration_ms}ms, {reading_units(item.text)}单位): {item.text}")
    if not short_hits:
        print("- 无")
    print()

    # 5. 疑似“暗空白”（硬窗口很长但字数很短，读完后可能空出 >=3 秒）
    hidden_blanks: list[tuple[Entry, float]] = []
    for item in descriptions:
        if item.duration_ms >= 4500:
            units = reading_units(item.text)
            est_read_sec = units / 4.5  # 仅粗估是否可能读完剩大片空白，绝非语速上限
            leftover = (item.duration_ms / 1000.0) - est_read_sec
            if leftover >= 3.0:
                hidden_blanks.append((item, leftover))
    print(f"## 5. 疑似“暗空白”提醒（读完后窗口可能仍余 >=3 秒，共 {len(hidden_blanks)} 条；检查是否漏动作或未拆条）")
    for item, leftover in hidden_blanks:
        print(
            f"- [{item.start_text}--{item.end_text}] 窗口 {item.duration_ms / 1000:.2f}s / "
            f"{reading_units(item.text)}单位（预计余空约 {leftover:.1f}s）: {item.text}"
        )
    if not hidden_blanks:
        print("- 无")
    print()

    # 6. 紧贴对白防读屏重读 & 疑似语音轻压对白 & 极短对白字幕提醒
    guard_hits: list[tuple[Entry, int, Subtitle]] = []
    voice_press_hits: list[tuple[Entry, int, float, Subtitle]] = []
    short_dialogues: list[Subtitle] = []
    if dialogue is not None:
        ordered_d = sorted(dialogue, key=lambda d: (d.start_ms, d.end_ms))
        short_dialogues = [d for d in ordered_d if (d.end_ms - d.start_ms) < args.short_dialogue_ms]
        for item in descriptions:
            units = reading_units(item.text)
            est_ms = int((units / 4.5) * 1000)
            for spoken in ordered_d:
                if spoken.start_ms >= item.end_ms:
                    gap = spoken.start_ms - item.end_ms
                    if gap < dialogue_guard_ms:
                        guard_hits.append((item, gap, spoken))
                    if gap < 500 and (item.start_ms + est_ms) > spoken.start_ms + 300:
                        over_sec = ((item.start_ms + est_ms) - spoken.start_ms) / 1000.0
                        voice_press_hits.append((item, gap, over_sec, spoken))
                    break

    print(f"## 6. 紧贴下句对白／防读屏重读提醒（<{dialogue_guard_ms}ms，共 {len(guard_hits)} 条）")
    if dialogue is None:
        print("- 未提供对白字幕，跳过检查")
    elif not guard_hits:
        print("- 无")
    else:
        for item, gap, spoken in guard_hits:
            print(f"- [{item.end_text}] 距下句对白 {gap}ms（下句：{spoken.text.splitlines()[0][:18]}）: {item.text}")
    print()

    print(f"## 7. 疑似语音轻压下句对白提醒（共 {len(voice_press_hits)} 条；优先微调空档或主角动作优先，或试听确认轻压可接受）")
    if dialogue is None:
        print("- 未提供对白字幕，跳过检查")
    elif not voice_press_hits:
        print("- 无")
    else:
        for item, gap, over_sec, spoken in voice_press_hits:
            print(
                f"- [{item.start_text}] 窗口 {item.duration_ms / 1000:.2f}s / {reading_units(item.text)}单位，"
                f"预计语音可能轻压下句对白约 {over_sec:.1f}s（下句：{spoken.text.splitlines()[0][:16]}）: {item.text}"
            )
    print()

    if dialogue is not None:
        print(f"## 8. 极短对白字幕提醒（<{args.short_dialogue_ms}ms，共 {len(short_dialogues)} 条；防一闪而过漏读）")
        for d in short_dialogues:
            print(f"- [{ms_to_timecode(d.start_ms)}--{ms_to_timecode(d.end_ms)}] ({d.end_ms - d.start_ms}ms): {d.text.replace(chr(10), ' / ')}")
        if not short_dialogues:
            print("- 无")
        print()

    # 9. 高密度 Top-N（描述性排序）
    scored = [
        (reading_units(item.text) * 1000 / item.duration_ms, reading_units(item.text), item)
        for item in descriptions
        if item.duration_ms > 0
    ]
    scored.sort(key=lambda x: x[0], reverse=True)
    top_n = scored[: max(0, args.top_dense)]
    print(f"## 9. 单位／秒密度最高 Top {len(top_n)}（仅用于安排试读顺序，非通过线）")
    for rate, units, item in top_n:
        print(f"- [{item.start_text}] {rate:.2f} 单位/秒（{units}单位 / {item.duration_ms / 1000:.2f}s）: {item.text}")
    if not top_n:
        print("- 无")
    print()

    # 10. 可选角色点名时间索引
    if args.names:
        names = [n.strip() for n in args.names.split(",") if n.strip()]
        print("## 10. 角色点名时间索引（用于身份硬核验）")
        for name in names:
            hits = [item for item in descriptions if name in item.text]
            print(f"### {name}（共 {len(hits)} 条）")
            for item in hits:
                print(f"- [{item.start_text}]: {item.text}")
        print()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
