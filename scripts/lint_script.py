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
    DEFAULT_LINT_REF_CPS,
    DEFAULT_LONG_UNITS,
    DEFAULT_MAX_CLAUSES,
    DEFAULT_SHORT_DIALOGUE_MS,
    DEFAULT_SHORT_WINDOW_MS,
    Entry,
    Subtitle,
    count_clauses,
    estimate_spoken_ms,
    identity,
    load_project_config,
    load_srt,
    load_working_csv,
    merge_dialogue_tracks,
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

FILLER_PHRASES = [
    "一言不发",
    "低头不语",
    "没有出声",
    "默不作声",
    "沉默不语",
    "停顿片刻",
    "一动不动地",
    "面无表情地",
    "定定望着",
    "缓缓地",
    "伸手去",
    "伸手把",
    "伸手拿",
    "伸手推",
    "伸手拉",
    "伸手按",
    "伸手换",
    "伸手扯",
    "伸手掀",
]

PRONOUN_RE = re.compile(r"[他她它]")
OVERRUN_TOLERANCE_MS = 250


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


def has_intervening_dialogue(
    ordered_dialogue: list[Subtitle], prev_end_ms: int, curr_start_ms: int
) -> bool:
    for spoken in ordered_dialogue:
        if spoken.start_ms >= curr_start_ms:
            break
        if spoken.end_ms > prev_end_ms:
            return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_file", nargs="?", type=Path, help="纯口述工作表 CSV 或 SRT")
    parser.add_argument("--project-dir", type=Path, help="项目目录（自动加载 草稿/项目配置.json）")
    parser.add_argument("--dialogue-srt", type=Path, help="核准对白字幕 SRT")
    parser.add_argument("--short-window-ms", type=int, default=DEFAULT_SHORT_WINDOW_MS)
    parser.add_argument("--short-dialogue-ms", type=int, default=DEFAULT_SHORT_DIALOGUE_MS)
    parser.add_argument("--dialogue-guard-ms", type=int, default=DEFAULT_DIALOGUE_GUARD_MS)
    parser.add_argument(
        "--ref-cps",
        type=float,
        default=DEFAULT_LINT_REF_CPS,
        help="估算疑似读不完与暗空白的参考语速（字/秒，默认 6.0，仅作软提醒非通过线）",
    )
    parser.add_argument(
        "--long-units",
        type=int,
        default=DEFAULT_LONG_UNITS,
        help="超长句瘦身候选的参考单位数阈值（默认 26，仅作软提醒）",
    )
    parser.add_argument(
        "--max-clauses",
        type=int,
        default=DEFAULT_MAX_CLAUSES,
        help="多分句瘦身候选的分句数阈值（默认 >=3 个分句触发软提醒）",
    )
    parser.add_argument("--top-dense", type=int, default=15, help="列出语速密度最高的条目数（默认 15）")
    parser.add_argument("--names", help="可选：逗号分隔的角色称谓清单，输出点名时间索引")
    args = parser.parse_args()

    if args.ref_cps <= 0:
        print("error: --ref-cps 必须大于 0", file=sys.stderr)
        return 1

    input_file = args.input_file
    dialogue_srt = args.dialogue_srt
    export_dialogue_srt: Path | None = None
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
        if config.get("export_dialogue_srt"):
            export_dialogue_srt = resolve_project_path(root, str(config["export_dialogue_srt"]))
        if "dialogue_guard_ms" in config:
            dialogue_guard_ms = int(config["dialogue_guard_ms"])

    if input_file is None:
        print("error: 请提供输入 CSV/SRT 文件或 --project-dir", file=sys.stderr)
        return 1

    try:
        entries = load_entries(input_file)
        base_dialogue = load_srt(dialogue_srt, "对白字幕") if dialogue_srt else None
        extra_dialogue = (
            load_srt(export_dialogue_srt, "外文对白字幕", allow_empty=True)
            if export_dialogue_srt is not None
            else None
        )
        dialogue = merge_dialogue_tracks(base_dialogue, extra_dialogue)
    except (OSError, UnicodeError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    descriptions = sorted(filter_descriptions(entries, dialogue), key=lambda e: (e.start_ms, e.end_ms, e.row))
    ordered_dialogue = sorted(dialogue, key=lambda d: (d.start_ms, d.end_ms)) if dialogue is not None else None

    print("# 口述脚本自动体检清单（仅供无损瘦身、人工试读与复核，绝不作删减核心信息的字数门槛）")
    print(f"- 文件：{input_file}")
    print(
        f"- 纯画面口述：{len(descriptions)} 条"
        + (f" | 核准对白轨：{len(ordered_dialogue)} 条" if ordered_dialogue is not None else "")
        + f" | 软估算参考语速：{args.ref_cps:g} 单位/秒（含标点停顿）"
    )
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

    # 3. 中文他／她／它纯听歧义（含对白后首条代词检查）
    pronoun_multi: list[Entry] = []
    pronoun_streaks: list[Entry] = []
    pronoun_after_dialogue: list[Entry] = []
    streak = 0
    prev_end_ms = 0
    for item in descriptions:
        intervened = (
            ordered_dialogue is not None
            and has_intervening_dialogue(ordered_dialogue, prev_end_ms, item.start_ms)
        )
        if intervened:
            streak = 0
        count = len(PRONOUN_RE.findall(item.text))
        if count >= 2:
            pronoun_multi.append(item)
        if count >= 1:
            if intervened:
                pronoun_after_dialogue.append(item)
            streak += 1
            if streak >= 3:
                pronoun_streaks.append(item)
        else:
            streak = 0
        prev_end_ms = item.end_ms

    print(
        f"## 3. 中文“他／她／它”纯听歧义复核（同句多代词 {len(pronoun_multi)} 条，"
        f"连续>=3条 {len(pronoun_streaks)} 条，对白后首条代词 {len(pronoun_after_dialogue)} 条）"
    )
    for item in pronoun_multi:
        print(f"- [同句多代词] [{item.start_text}]: {item.text}")
    for item in pronoun_streaks:
        print(f"- [连续代词>=3] [{item.start_text}]: {item.text}")
    for item in pronoun_after_dialogue:
        print(f"- [对白后首条代词] [{item.start_text}]: {item.text}")
    if not pronoun_multi and not pronoun_streaks and not pronoun_after_dialogue:
        print("- 无")
    print()

    # 4. 超长句／多分句瘦身候选（不设字数红线，提示优先无损精简或拆条）
    long_or_busy: list[tuple[Entry, int, int, float]] = []
    for item in descriptions:
        units = reading_units(item.text)
        clauses = count_clauses(item.text)
        est_sec = estimate_spoken_ms(item.text, args.ref_cps) / 1000.0
        is_long = units >= args.long_units
        is_busy_clauses = (clauses >= args.max_clauses and units >= 18) or clauses >= (args.max_clauses + 1)
        if is_long or is_busy_clauses:
            long_or_busy.append((item, units, clauses, est_sec))
    print(
        f"## 4. 超长句／多分句瘦身候选（>={args.long_units}单位，或 >={args.max_clauses}分句且>=18单位，共 {len(long_or_busy)} 条；"
        "优先删重复定语／过程词或按节拍拆条，禁电报腔）"
    )
    for item, units, clauses, est_sec in long_or_busy:
        tags = []
        if units >= args.long_units:
            tags.append(f"{units}单位")
        if (clauses >= args.max_clauses and units >= 18) or clauses >= (args.max_clauses + 1):
            tags.append(f"{clauses}分句")
        print(
            f"- [{item.start_text}] ({' / '.join(tags)}，窗口 {item.duration_ms / 1000:.2f}s，"
            f"预计朗读约 {est_sec:.1f}s): {item.text}"
        )
    if not long_or_busy:
        print("- 无")
    print()

    # 5. 常见注水套话与冗余过程词提醒
    filler_hits = [(item, [w for w in FILLER_PHRASES if w in item.text]) for item in descriptions]
    filler_hits = [(item, hits) for item, hits in filler_hits if hits]
    print(f"## 5. 常见注水套话与冗余过程词提醒（{len(filler_hits)} 条；仅在有戏剧必要时保留，其余可直接精简）")
    for item, hits in filler_hits:
        print(f"- [{item.start_text}] 命中({','.join(hits)}): {item.text}")
    if not filler_hits:
        print("- 无")
    print()

    # 6. 极短窗口预警
    short_hits = [item for item in descriptions if 0 < item.duration_ms < args.short_window_ms]
    print(
        f"## 6. 极短窗口预警（<{args.short_window_ms}ms，共 {len(short_hits)} 条；"
        "优先写单动作短句并试听，切忌删主体/对象）"
    )
    for item in short_hits:
        print(f"- [{item.start_text}] ({item.duration_ms}ms, {reading_units(item.text)}单位): {item.text}")
    if not short_hits:
        print("- 无")
    print()

    # 7. 疑似“暗空白”（硬窗口很长但读完后仍余 >=3 秒）
    hidden_blanks: list[tuple[Entry, float]] = []
    for item in descriptions:
        if item.duration_ms >= 4500:
            est_read_sec = estimate_spoken_ms(item.text, args.ref_cps) / 1000.0
            leftover = (item.duration_ms / 1000.0) - est_read_sec
            if leftover >= 3.0:
                hidden_blanks.append((item, leftover))
    print(
        f"## 7. 疑似“暗空白”提醒（读完后窗口可能仍余 >=3 秒，共 {len(hidden_blanks)} 条；检查是否漏动作或未拆条）"
    )
    for item, leftover in hidden_blanks:
        print(
            f"- [{item.start_text}--{item.end_text}] 窗口 {item.duration_ms / 1000:.2f}s / "
            f"{reading_units(item.text)}单位（预计余空约 {leftover:.1f}s）: {item.text}"
        )
    if not hidden_blanks:
        print("- 无")
    print()

    # 8. 紧贴下句对白／防读屏重读提醒 & 9. 疑似读不完（撞下一条口述或轻压下句对白）& 10. 极短对白
    guard_hits: list[tuple[Entry, int, Subtitle]] = []
    overrun_hits: list[tuple[str, Entry, int, float, str]] = []
    short_dialogues: list[Subtitle] = []
    if ordered_dialogue is not None:
        short_dialogues = [d for d in ordered_dialogue if (d.end_ms - d.start_ms) < args.short_dialogue_ms]

    for idx, item in enumerate(descriptions):
        est_ms = estimate_spoken_ms(item.text, args.ref_cps)
        next_desc = descriptions[idx + 1] if idx + 1 < len(descriptions) else None
        next_dialogue: Subtitle | None = None
        if ordered_dialogue is not None:
            for spoken in ordered_dialogue:
                if spoken.start_ms >= item.end_ms:
                    next_dialogue = spoken
                    gap = spoken.start_ms - item.end_ms
                    if gap < dialogue_guard_ms:
                        guard_hits.append((item, gap, spoken))
                    break

        # 确定紧邻的下一个需要避让的听觉事件（下一条口述 vs 下一句对白，取更早者）
        next_is_dialogue = False
        next_start_ms: int | None = None
        next_label = ""
        if next_dialogue is not None and (next_desc is None or next_dialogue.start_ms <= next_desc.start_ms):
            next_is_dialogue = True
            next_start_ms = next_dialogue.start_ms
            next_label = f"下句对白：{next_dialogue.text.splitlines()[0][:16]}"
        elif next_desc is not None:
            next_start_ms = next_desc.start_ms
            next_label = f"下条口述 [{next_desc.start_text}]：{next_desc.text[:14]}"

        if next_start_ms is not None and (item.start_ms + est_ms) > (next_start_ms + OVERRUN_TOLERANCE_MS):
            over_sec = ((item.start_ms + est_ms) - next_start_ms) / 1000.0
            kind = "疑似语音轻压下句对白" if next_is_dialogue else "疑似读不完撞下条口述"
            overrun_hits.append((kind, item, est_ms, over_sec, next_label))

    print(f"## 8. 紧贴下句对白／防读屏重读提醒（<{dialogue_guard_ms}ms，共 {len(guard_hits)} 条）")
    if ordered_dialogue is None:
        print("- 未提供对白字幕，跳过检查")
    elif not guard_hits:
        print("- 无")
    else:
        for item, gap, spoken in guard_hits:
            print(f"- [{item.end_text}] 距下句对白 {gap}ms（下句：{spoken.text.splitlines()[0][:18]}）: {item.text}")
    print()

    severe_overruns = sum(1 for _, _, _, over_sec, _ in overrun_hits if over_sec >= 1.0)
    print(
        f"## 9. 疑似读不完／撞下条口述或语音轻压下句对白提醒（共 {len(overrun_hits)} 条，其中预计超出 >=1.0s 高危 {severe_overruns} 条；"
        "已计入标点停顿，优先无损瘦身或拆条，或试听确认）"
    )
    if not overrun_hits:
        print("- 无")
    else:
        for kind, item, est_ms, over_sec, next_label in overrun_hits:
            print(
                f"- [{kind}] [{item.start_text}] 窗口 {item.duration_ms / 1000:.2f}s / "
                f"{reading_units(item.text)}单位（预计朗读约 {est_ms / 1000:.1f}s，可能超出约 {over_sec:.1f}s；"
                f"{next_label}）: {item.text}"
            )
    print()

    print(f"## 10. 极短对白字幕提醒（<{args.short_dialogue_ms}ms，共 {len(short_dialogues)} 条；防一闪而过漏读）")
    if ordered_dialogue is None:
        print("- 未提供对白字幕，跳过检查")
    elif not short_dialogues:
        print("- 无")
    else:
        for d in short_dialogues:
            print(
                f"- [{ms_to_timecode(d.start_ms)}--{ms_to_timecode(d.end_ms)}] "
                f"({d.end_ms - d.start_ms}ms): {d.text.replace(chr(10), ' / ')}"
            )
    print()

    # 11. 高密度 Top-N（描述性排序）
    scored = [
        (
            reading_units(item.text) * 1000 / item.duration_ms,
            reading_units(item.text),
            estimate_spoken_ms(item.text, args.ref_cps) / 1000.0,
            item,
        )
        for item in descriptions
        if item.duration_ms > 0
    ]
    scored.sort(key=lambda x: x[0], reverse=True)
    top_n = scored[: max(0, args.top_dense)]
    print(f"## 11. 单位／秒密度最高 Top {len(top_n)}（仅用于安排试读与瘦身顺序，非通过线）")
    for rate, units, est_sec, item in top_n:
        print(
            f"- [{item.start_text}] {rate:.2f} 单位/秒（{units}单位 / 窗口 {item.duration_ms / 1000:.2f}s，"
            f"预计朗读约 {est_sec:.1f}s）: {item.text}"
        )
    if not top_n:
        print("- 无")
    print()

    # 12. 可选角色点名时间索引
    if args.names:
        names = [n.strip() for n in args.names.split(",") if n.strip()]
        print("## 12. 角色点名时间索引（用于身份硬核验）")
        for name in names:
            hits = [item for item in descriptions if name in item.text]
            print(f"### {name}（共 {len(hits)} 条）")
            for item in hits:
                print(f"- [{item.start_text}]: {item.text}")
        print()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
