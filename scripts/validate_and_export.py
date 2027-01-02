#!/usr/bin/env python3
"""Validate pure-description track, auto-mix dialogue track on export, and verify SRT / optional LRC."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
import argparse
import csv
import io
import re
import shutil
import sys
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    CHG_ID_RE,
    DEFAULT_DIALOGUE_GUARD_MS,
    DEFAULT_LONG_CUE_MAX_MS,
    DEFAULT_LONG_CUE_WARNING_MS,
    DEFAULT_LONG_GAP_MS,
    DEFAULT_MAX_SYNC_ADVANCE_MS,
    DEFAULT_READING_BUFFER_MS,
    EXCEPTION_HEADERS,
    EXCEPTION_TYPES,
    EXC_ID_RE,
    FORBIDDEN_LABEL_RE,
    LRC_LINE_RE,
    MEASURED_READING_METHODS,
    READING_HEADERS,
    READ_ID_RE,
    REVISION_CHANGE_HEADERS,
    REVISION_CHANGE_TYPES,
    ROLE_DESCRIPTION,
    ROLE_MARKERS,
    ROLE_SUBTITLE,
    SND_ID_RE,
    SOUND_HEADERS,
    SOUND_RELATIONS,
    VALID_END_PUNCTUATION,
    Entry,
    Subtitle,
    extract_timecode_refs,
    identity,
    load_project_config,
    load_srt,
    load_working_csv,
    merge_dialogue_tracks,
    ms_to_lrc,
    ms_to_srt,
    ms_to_timecode,
    notes_section,
    was_watched,
    timing_risks, risk_summary, work_dir,
    DEFAULT_LINT_REF_CPS,
    reading_units,
    resolve_project_path,
    sha256,
    timecode_to_ms,
    Layout,
    config_root,
)


@dataclass(frozen=True)
class ReadingMetric:
    entry: Entry
    units: int
    rate: float


@dataclass(frozen=True)
class MeasuredSpeech:
    entry: Entry
    raw_start_ms: int
    raw_end_ms: int
    start_ms: int
    end_ms: int


def validate_pure_descriptions(
    descriptions: list[Entry], dialogue: list[Subtitle] | None
) -> list[str]:
    errors: list[str] = []
    if len({identity(item) for item in descriptions}) != len(descriptions):
        errors.append("纯画面口述表中存在完全重复的条目")

    dialogue_set = {identity(item) for item in dialogue or []}
    for item in descriptions:
        if identity(item) in dialogue_set:
            errors.append(
                f"第 {item.row} 行 [{item.start_text}] 混入了对白字幕；双轨模式下口述表只写画面口述，"
                "对白请放在校对字幕.srt，导出时会自动混轨"
            )
        if item.text != item.text.strip():
            errors.append(f"第 {item.row} 行 [{item.start_text}]：正文首尾不得有空白")
        if "\n" in item.text:
            errors.append(f"第 {item.row} 行 [{item.start_text}]：画面口述正文必须保持单行")
        if FORBIDDEN_LABEL_RE.search(item.text):
            errors.append(f"第 {item.row} 行 [{item.start_text}]：正文不得使用口述／字幕／歌声／对白等分类前缀")
        if item.text and item.text[-1] not in VALID_END_PUNCTUATION:
            errors.append(
                f"第 {item.row} 行 [{item.start_text}]：画面口述须以自然句末标点或合法成对标点结束（当前结尾“{item.text[-1]}”）"
            )
    return errors


def validate_description_overlaps(descriptions: list[Entry]) -> list[str]:
    errors: list[str] = []
    ordered = sorted(descriptions, key=lambda e: (e.start_ms, e.end_ms, e.row))
    for prev, curr in zip(ordered, ordered[1:]):
        if curr.start_ms < prev.end_ms:
            errors.append(
                f"画面口述彼此重叠：[{prev.start_text}--{prev.end_text}] 与 [{curr.start_text}--{curr.end_text}]"
            )
    return errors


def validate_reading_rates(descriptions: list[Entry]) -> tuple[list[str], list[ReadingMetric]]:
    errors: list[str] = []
    metrics: list[ReadingMetric] = []
    for item in descriptions:
        if item.duration_ms <= 0:
            continue
        units = reading_units(item.text)
        if units == 0:
            errors.append(f"第 {item.row} 行 [{item.start_text}]：正文没有可朗读的汉字、字母或数字")
            continue
        metrics.append(ReadingMetric(item, units, units * 1000 / item.duration_ms))
    return errors, metrics


def validate_cue_granularity(
    descriptions: list[Entry],
    approved_long_starts: set[int],
    warning_ms: int,
    maximum_ms: int,
) -> tuple[list[str], list[str], set[int]]:
    errors: list[str] = []
    warnings: list[str] = []
    used: set[int] = set()
    for item in descriptions:
        if item.duration_ms > maximum_ms:
            if item.start_ms in approved_long_starts:
                used.add(item.start_ms)
                warnings.append(
                    f"已批准超长条目 [{item.start_text}]：{item.duration_ms / 1000:.3f} 秒；须确认为静态长文字或单一持续画面"
                )
            else:
                warnings.append(
                    f"第 {item.row} 行 [{item.start_text}] 窗口长达 {item.duration_ms / 1000:.3f} 秒，"
                    f"超过 {maximum_ms / 1000:g} 秒参考线；若含多个动作节拍建议拆条，单一持续画面或长字卡可保留"
                )
        elif item.duration_ms > warning_ms:
            warnings.append(
                f"第 {item.row} 行 [{item.start_text}] 窗口为 {item.duration_ms / 1000:.3f} 秒，"
                f"超过内部可配置的 {warning_ms / 1000:g} 秒，请确认未合并不同动作节拍"
            )
    for start_ms in sorted(approved_long_starts - used):
        errors.append(
            f"批准的超长条目 [{ms_to_timecode(start_ms)}] 当前未超过 {maximum_ms / 1000:g} 秒，请移除失效批准"
        )
    return errors, warnings, used


def validate_dialogue_display_separation(
    descriptions: list[Entry],
    dialogue: list[Subtitle],
    approved_voice_press_starts: dict[int, tuple[int, int]],
    guard_ms: int,
) -> tuple[list[str], list[str]]:
    """Enforce zero SRT display-time overlap with dialogue (prevents screen-reader double reading)."""
    errors: list[str] = []
    warnings: list[str] = []
    ordered_dialogue = sorted(dialogue, key=lambda item: (item.start_ms, item.end_ms))
    cursor = 0
    for item in sorted(descriptions, key=lambda entry: (entry.start_ms, entry.end_ms)):
        while cursor < len(ordered_dialogue) and ordered_dialogue[cursor].end_ms <= item.start_ms:
            cursor += 1
        probe = cursor
        overlapped = False
        while probe < len(ordered_dialogue) and ordered_dialogue[probe].start_ms < item.end_ms:
            spoken = ordered_dialogue[probe]
            if spoken.end_ms > item.start_ms:
                errors.append(
                    f"SRT 显示时间重叠（易致读屏重读两遍或歌词重复）："
                    f"口述 [{item.start_text}--{item.end_text}] 与对白 "
                    f"[{ms_to_timecode(spoken.start_ms)}--{ms_to_timecode(spoken.end_ms)}] 重叠；"
                    "即使语音获批轻压对白，SRT 显示结束时间也必须早于下句对白起点"
                )
                overlapped = True
                break
            probe += 1
        if not overlapped and guard_ms > 0:
            next_probe = probe
            while next_probe < len(ordered_dialogue):
                spoken = ordered_dialogue[next_probe]
                if spoken.start_ms >= item.end_ms:
                    gap = spoken.start_ms - item.end_ms
                    if gap < guard_ms:
                        if item.start_ms in approved_voice_press_starts:
                            warnings.append(
                                f"已批准语音轻压对白 [{item.start_text}]：显示距下句对白 {gap}ms，仍需注意朗读时长"
                            )
                        else:
                            warnings.append(
                                f"防重读提醒：[{item.start_text}] 结束距下句对白仅 {gap} 毫秒"
                                f"（小于安全间隔 {guard_ms} 毫秒），请确认读屏不会重读"
                            )
                    break
                next_probe += 1
    return errors, warnings


def validate_exception_audit(
    path: Path,
    program_end: int,
    descriptions: list[Entry],
    dialogue: list[Subtitle] | None,
    max_advance_ms: int,
) -> tuple[int, dict[int, tuple[int, int]], set[int], int, int, list[str], list[str]]:
    """Validate timestamp-anchored sync/exception records. Empty table is valid."""
    errors: list[str] = []
    warnings: list[str] = []
    approved_voice_press: dict[int, tuple[int, int]] = {}
    approved_longs: set[int] = set()
    if not path.is_file():
        return 0, approved_voice_press, approved_longs, 0, 0, [f"找不到特殊口述记录：{path}"], warnings
    try:
        source = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return 0, approved_voice_press, approved_longs, 0, 0, ["特殊口述记录必须使用 UTF-8 编码"], warnings
    reader = csv.DictReader(io.StringIO(source, newline=""))
    if reader.fieldnames != EXCEPTION_HEADERS:
        return (
            0,
            approved_voice_press,
            approved_longs,
            0,
            0,
            [f"特殊口述记录表头必须严格为：{','.join(EXCEPTION_HEADERS)}"],
            warnings,
        )
    rows = list(reader)
    if not rows:
        return 0, approved_voice_press, approved_longs, 0, 0, errors, warnings

    by_start = {item.start_ms: item for item in descriptions}
    seen_ids: set[str] = set()
    seen_pairs: set[tuple[int, str]] = set()
    maximum_advance = 0
    maximum_delay = 0

    for index, row in enumerate(rows, 1):
        row_number = index + 1
        values = {header: (row.get(header) or "").strip() for header in EXCEPTION_HEADERS}
        missing = [header for header, value in values.items() if not value]
        if missing:
            errors.append(f"特殊口述记录第 {row_number} 行有空字段：{','.join(missing)}")

        exc_id = values["例外编号"]
        match = EXC_ID_RE.fullmatch(exc_id)
        if not match:
            errors.append(f"特殊口述记录第 {row_number} 行：编号必须使用 EXC_0001 格式")
        elif int(match.group(1)) != index:
            errors.append(f"特殊口述记录第 {row_number} 行：编号应为 EXC_{index:04d}")
        if exc_id in seen_ids:
            errors.append(f"特殊口述记录第 {row_number} 行：编号 {exc_id} 重复")
        seen_ids.add(exc_id)

        item: Entry | None = None
        try:
            ref_ms = timecode_to_ms(values["口述开始时间"])
            item = by_start.get(ref_ms)
            if item is None:
                errors.append(f"特殊口述记录第 {row_number} 行：找不到开始时间为 {values['口述开始时间']} 的画面口述")
        except ValueError as error:
            errors.append(f"特殊口述记录第 {row_number} 行口述开始时间：{error}")
            ref_ms = -1

        exc_type = values["例外类型"]
        if exc_type not in EXCEPTION_TYPES:
            errors.append(
                f"特殊口述记录第 {row_number} 行：例外类型只能是{'／'.join(sorted(EXCEPTION_TYPES))}"
            )
        elif ref_ms >= 0:
            pair = (ref_ms, exc_type)
            if pair in seen_pairs:
                errors.append(f"特殊口述记录第 {row_number} 行：[{values['口述开始时间']}] 的 {exc_type} 重复登记")
            seen_pairs.add(pair)

        if values["批准来源"] == "不适用" or values["理由与画面证据"] == "不适用":
            errors.append(f"特殊口述记录第 {row_number} 行：例外条目必须写明批准来源和理由与画面证据")

        if item is not None and exc_type in {"获批提前", "获批延后补述"}:
            try:
                visual_start = timecode_to_ms(values["真实画面开始"])
            except ValueError as error:
                errors.append(f"特殊口述记录第 {row_number} 行真实画面开始：{error}")
                visual_start = -1
            try:
                visual_end = timecode_to_ms(values["真实画面结束"])
            except ValueError as error:
                errors.append(f"特殊口述记录第 {row_number} 行真实画面结束：{error}")
                visual_end = -1
            try:
                offset_ms = int(values["偏移毫秒"])
                if offset_ms <= 0:
                    raise ValueError
            except ValueError:
                errors.append(f"特殊口述记录第 {row_number} 行：偏移毫秒必须为正整数")
                offset_ms = -1

            if visual_start >= 0 and visual_end >= 0:
                if visual_end <= visual_start:
                    errors.append(f"特殊口述记录第 {row_number} 行：真实画面结束必须晚于开始")
                if visual_end > program_end:
                    errors.append(f"特殊口述记录第 {row_number} 行真实画面越过节目终点")

            if exc_type == "获批提前" and visual_start >= 0:
                actual_advance = visual_start - item.start_ms
                maximum_advance = max(maximum_advance, max(0, actual_advance))
                if actual_advance <= 0:
                    errors.append(f"特殊口述记录第 {row_number} 行：[{item.start_text}] 标为获批提前，但触发点未早于画面开始")
                elif offset_ms >= 0 and offset_ms != actual_advance:
                    errors.append(f"特殊口述记录第 {row_number} 行：提前偏移应为 {actual_advance} 毫秒")
                if values["合法空档开始"] != "不适用":
                    errors.append(f"特殊口述记录第 {row_number} 行：获批提前的合法空档开始须填“不适用”")
                if actual_advance > max_advance_ms:
                    warnings.append(
                        f"已逐条批准超默认上限提前 [{item.start_text}]：提前 {actual_advance} 毫秒"
                        f"（默认参考上限 {max_advance_ms} 毫秒；批准来源：{values['批准来源']}）"
                    )

            elif exc_type == "获批延后补述" and visual_start >= 0 and visual_end >= 0:
                actual_delay = item.start_ms - visual_end
                maximum_delay = max(maximum_delay, max(0, actual_delay))
                if actual_delay <= 0:
                    errors.append(f"特殊口述记录第 {row_number} 行：[{item.start_text}] 标为获批延后补述，但触发点未晚于真实画面结束")
                elif offset_ms >= 0 and offset_ms != actual_delay:
                    errors.append(f"特殊口述记录第 {row_number} 行：延后偏移应为 {actual_delay} 毫秒")
                try:
                    legal_gap_start = timecode_to_ms(values["合法空档开始"])
                except ValueError as error:
                    errors.append(f"特殊口述记录第 {row_number} 行合法空档开始：{error}")
                    legal_gap_start = -1
                if legal_gap_start >= 0:
                    if item.start_ms < legal_gap_start:
                        errors.append(f"特殊口述记录第 {row_number} 行：[{item.start_text}] 触发点早于所记首个合法空档开始")
                    if dialogue is not None:
                        overlapping_dialogue = [
                            spoken for spoken in dialogue if spoken.start_ms < visual_end and spoken.end_ms > visual_start
                        ]
                        if overlapping_dialogue:
                            dialogue_end = max(spoken.end_ms for spoken in overlapping_dialogue)
                            if legal_gap_start < dialogue_end:
                                errors.append(f"特殊口述记录第 {row_number} 行：合法空档开始早于相关对白结束")
                        intervening = [
                            spoken for spoken in dialogue if spoken.start_ms < item.start_ms and spoken.end_ms > legal_gap_start
                        ]
                        if intervening:
                            errors.append(
                                f"特殊口述记录第 {row_number} 行：合法空档开始与触发点之间存在新对白，非首个合法空档"
                            )

        elif item is not None and exc_type == "获批语音轻压对白":
            try:
                target = timecode_to_ms(values["合法空档开始"])
                limit = int(values["偏移毫秒"])
                upcoming = [d for d in dialogue or [] if d.start_ms >= item.end_ms]
                if not upcoming or target != min(d.start_ms for d in upcoming):
                    raise ValueError("须指定紧邻的下一句对白起点")
                matches = [d for d in upcoming if d.start_ms == target]
                if len(matches) != 1 or not 0 < limit < matches[0].end_ms - target:
                    raise ValueError("目标对白须唯一，允许时长须为正且短于该句")
                approved_voice_press[item.start_ms] = (target, limit)
            except ValueError as error:
                errors.append(f"特殊口述记录第 {row_number} 行轻压范围无效：{error}")
        elif item is not None and exc_type == "获批超长画面":
            approved_longs.add(item.start_ms)

        if values["复核结论"] != "通过":
            errors.append(f"特殊口述记录第 {row_number} 行：复核结论必须为“通过”")

    return len(rows), approved_voice_press, approved_longs, maximum_advance, maximum_delay, errors, warnings


def validate_sound_audit(
    path: Path, program_end: int, descriptions: list[Entry]
) -> tuple[int, list[str]]:
    errors: list[str] = []
    if not path.is_file():
        return 0, [f"找不到关键原声记录：{path}"]
    try:
        source = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return 0, ["关键原声记录必须使用 UTF-8 编码"]
    reader = csv.DictReader(io.StringIO(source, newline=""))
    if reader.fieldnames != SOUND_HEADERS:
        return 0, [f"关键原声记录表头必须严格为：{','.join(SOUND_HEADERS)}"]
    rows = list(reader)
    if not rows:
        return 0, errors

    by_start = {item.start_ms: item for item in descriptions}
    previous_start = -1
    seen: set[str] = set()
    for index, row in enumerate(rows, 1):
        row_number = index + 1
        values = {header: (row.get(header) or "").strip() for header in SOUND_HEADERS}
        missing = [header for header, value in values.items() if not value]
        if missing:
            errors.append(f"关键原声记录第 {row_number} 行有空字段：{','.join(missing)}")

        sound_id = values["声音事件编号"]
        match = SND_ID_RE.fullmatch(sound_id)
        if not match:
            errors.append(f"关键原声记录第 {row_number} 行：编号必须使用 SND_0001 格式")
        elif int(match.group(1)) != index:
            errors.append(f"关键原声记录第 {row_number} 行：编号应为 SND_{index:04d}")
        if sound_id in seen:
            errors.append(f"关键原声记录第 {row_number} 行：编号 {sound_id} 重复")
        seen.add(sound_id)

        try:
            start_ms = timecode_to_ms(values["开始时间"])
        except ValueError as error:
            errors.append(f"关键原声记录第 {row_number} 行开始时间：{error}")
            start_ms = -1
        try:
            end_ms = timecode_to_ms(values["结束时间"])
        except ValueError as error:
            errors.append(f"关键原声记录第 {row_number} 行结束时间：{error}")
            end_ms = -1
        if start_ms >= 0 and end_ms >= 0:
            if end_ms <= start_ms:
                errors.append(f"关键原声记录第 {row_number} 行：结束必须晚于开始")
            if start_ms < previous_start:
                errors.append(f"关键原声记录第 {row_number} 行：事件未按开始时间升序排列")
            if end_ms > program_end:
                errors.append(f"关键原声记录第 {row_number} 行越过节目终点")
            previous_start = start_ms

        understandable = values["仅凭原声能否唯一理解"]
        if understandable not in {"是", "否", "部分"}:
            errors.append(f"关键原声记录第 {row_number} 行：仅凭原声能否唯一理解只能填写“是／否／部分”")
        disposition = values["处理结论"]
        if disposition not in {"口述已覆盖", "原声已足够"}:
            errors.append(f"关键原声记录第 {row_number} 行：处理结论只能填写“口述已覆盖／原声已足够”")

        coverage = values["成稿覆盖时间点"]
        required_fragments_text = values["必需文案片段"]
        if disposition == "原声已足够":
            if coverage != "原声已足够":
                errors.append(f"关键原声记录第 {row_number} 行：原声已足够时，成稿覆盖时间点须填“原声已足够”")
            if understandable != "是":
                errors.append(f"关键原声记录第 {row_number} 行：原声不能唯一理解时不得标记“原声已足够”")
            if values["需补足的视觉关系"] != "不适用" or required_fragments_text != "不适用":
                errors.append(f"关键原声记录第 {row_number} 行：原声已足够时，视觉关系和必需片段须填“不适用”")
        else:
            ref_texts = extract_timecode_refs(coverage)
            ref_starts: set[int] = set()
            if not ref_texts:
                errors.append(f"关键原声记录第 {row_number} 行：口述已覆盖时须列出覆盖口述的开始时间 HH:MM:SS.mmm")
            for rt in ref_texts:
                try:
                    ms = timecode_to_ms(rt)
                    if ms not in by_start:
                        errors.append(f"关键原声记录第 {row_number} 行引用的时间点不存在对应画面口述：{rt}")
                    else:
                        ref_starts.add(ms)
                except ValueError as error:
                    errors.append(f"关键原声记录第 {row_number} 行覆盖时间点 {rt}：{error}")

            if values["需补足的视觉关系"] == "不适用":
                errors.append(f"关键原声记录第 {row_number} 行：口述已覆盖时必须明确需补足的视觉关系")
            required_relations = [r.strip() for r in values["需补足的视觉关系"].split("|") if r.strip()]
            if len(required_relations) != len(set(required_relations)):
                errors.append(f"关键原声记录第 {row_number} 行：需补足的视觉关系不得重复")
            unknown_relations = set(required_relations) - SOUND_RELATIONS
            if unknown_relations:
                errors.append(f"关键原声记录第 {row_number} 行：未知视觉关系：{','.join(sorted(unknown_relations))}")
            mapping: dict[str, str] = {}
            if required_fragments_text == "不适用":
                errors.append(f"关键原声记录第 {row_number} 行：口述已覆盖时必须填写“关系=逐字片段”映射")
            else:
                for item_text in required_fragments_text.split("|"):
                    if "=" not in item_text:
                        errors.append(f"关键原声记录第 {row_number} 行：必需文案片段须使用“关系=逐字片段”格式")
                        continue
                    relation, fragment = (part.strip() for part in item_text.split("=", 1))
                    if not relation or not fragment:
                        errors.append(f"关键原声记录第 {row_number} 行：语义映射的关系和片段不能为空")
                        continue
                    if relation in mapping:
                        errors.append(f"关键原声记录第 {row_number} 行：语义映射关系 {relation} 重复")
                    mapping[relation] = fragment
            missing_rel = set(required_relations) - mapping.keys()
            extra_rel = mapping.keys() - set(required_relations)
            if missing_rel:
                errors.append(f"关键原声记录第 {row_number} 行缺少语义映射：{','.join(sorted(missing_rel))}")
            if extra_rel:
                errors.append(f"关键原声记录第 {row_number} 行映射了未声明的关系：{','.join(sorted(extra_rel))}")
            covered_text = "\n".join(by_start[ms].text for ms in sorted(ref_starts))
            for relation, fragment in mapping.items():
                if fragment not in covered_text:
                    errors.append(
                        f"关键原声记录第 {row_number} 行：所列覆盖条目正文未承载 {relation} 的片段“{fragment}”"
                    )
        if values["复核结论"] != "通过":
            errors.append(f"关键原声记录第 {row_number} 行：复核结论必须为“通过”")
    return len(rows), errors


def validate_reading_audit(
    path: Path,
    descriptions: list[Entry],
    dialogue: list[Subtitle] | None,
    approved_voice_press_starts: dict[int, tuple[int, int]],
    program_end: int,
    buffer_ms: int,
) -> tuple[int, list[MeasuredSpeech] | None, list[str]]:
    errors: list[str] = []
    if not path.is_file():
        return 0, None, [f"找不到实测朗读记录：{path}"]
    try:
        source = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return 0, None, ["实测朗读记录必须使用 UTF-8 编码"]
    reader = csv.DictReader(io.StringIO(source, newline=""))
    if reader.fieldnames != READING_HEADERS:
        return 0, None, [f"实测朗读记录表头必须严格为：{','.join(READING_HEADERS)}"]
    rows = list(reader)
    if not rows:
        return 0, None, errors

    by_start = {item.start_ms: item for item in descriptions}
    referenced: Counter[int] = Counter()
    measured: list[MeasuredSpeech] = []
    for index, row in enumerate(rows, 1):
        row_number = index + 1
        values = {header: (row.get(header) or "").strip() for header in READING_HEADERS}
        missing = [header for header, value in values.items() if not value]
        if missing:
            errors.append(f"实测朗读记录第 {row_number} 行有空字段：{','.join(missing)}")

        trial_id = values["试读编号"]
        match = READ_ID_RE.fullmatch(trial_id)
        if not match:
            errors.append(f"实测朗读记录第 {row_number} 行：编号必须使用 READ_0001 格式")
        elif int(match.group(1)) != index:
            errors.append(f"实测朗读记录第 {row_number} 行：编号应为 READ_{index:04d}")

        item: Entry | None = None
        try:
            ref_ms = timecode_to_ms(values["口述开始时间"])
            item = by_start.get(ref_ms)
            if item is None:
                errors.append(f"实测朗读记录第 {row_number} 行：找不到开始时间为 {values['口述开始时间']} 的画面口述")
            else:
                referenced[ref_ms] += 1
        except ValueError as error:
            errors.append(f"实测朗读记录第 {row_number} 行口述开始时间：{error}")

        if values["实测方式"] not in MEASURED_READING_METHODS:
            errors.append(
                f"实测朗读记录第 {row_number} 行：实测方式只能填写{'／'.join(sorted(MEASURED_READING_METHODS))}"
            )
        if item is not None:
            try:
                raw_start = timecode_to_ms(values["实测开始时间"])
            except ValueError as error:
                errors.append(f"实测朗读记录第 {row_number} 行实测开始时间：{error}")
                raw_start = -1
            try:
                raw_end = timecode_to_ms(values["实测完成时间"])
            except ValueError as error:
                errors.append(f"实测朗读记录第 {row_number} 行实测完成时间：{error}")
                raw_end = -1
            if raw_start >= 0 and raw_end >= 0:
                if raw_end <= raw_start:
                    errors.append(f"实测朗读记录第 {row_number} 行：实测完成时间必须晚于开始")
                if raw_start < item.start_ms:
                    errors.append(f"实测朗读记录第 {row_number} 行：实测朗读早于口述触发点")
                occ_start = max(0, raw_start - buffer_ms)
                occ_end = raw_end + buffer_ms
                if occ_end > program_end:
                    errors.append(f"实测朗读记录第 {row_number} 行：实测朗读加保护量越过节目终点")
                measured.append(MeasuredSpeech(item, raw_start, raw_end, occ_start, occ_end))

        if values["复核结论"] != "通过":
            errors.append(f"实测朗读记录第 {row_number} 行：复核结论必须为“通过”")

    for start_ms in sorted(by_start):
        count = referenced[start_ms]
        if count == 0:
            errors.append(
                f"实测朗读记录未覆盖画面口述 [{ms_to_timecode(start_ms)}]（须全量实测才可计算有效空隙）"
            )
        elif count > 1:
            errors.append(f"实测朗读记录重复覆盖：[{ms_to_timecode(start_ms)}]")

    ordered_measured = sorted(measured, key=lambda m: (m.start_ms, m.end_ms))
    for prev, curr in zip(ordered_measured, ordered_measured[1:]):
        if curr.start_ms < prev.end_ms:
            errors.append(
                f"实测朗读占用（含 {buffer_ms}ms 保护量）重叠：[{prev.entry.start_text}] 与 [{curr.entry.start_text}]"
            )
    if dialogue is not None:
        for speech in ordered_measured:
            allowance = approved_voice_press_starts.get(speech.entry.start_ms)
            for spoken in dialogue:
                if (allowance and spoken.start_ms == allowance[0]
                        and speech.raw_start_ms < spoken.start_ms
                        and speech.raw_end_ms <= spoken.start_ms + allowance[1]):
                    continue
                if spoken.start_ms < speech.end_ms and spoken.end_ms > speech.start_ms:
                    errors.append(
                        f"实测朗读占用（含 {buffer_ms}ms 保护量）侵入对白：[{speech.entry.start_text}] / "
                        f"{ms_to_srt(spoken.start_ms)}--{ms_to_srt(spoken.end_ms)}"
                    )
                    break

    complete = measured if (not errors and len(measured) == len(descriptions)) else None
    return len(rows), complete, errors


def validate_revision_changes(
    change_audit_path: Path,
    baseline_path: Path,
    descriptions: list[Entry],
    dialogue: list[Subtitle] | None,
    program_end: int,
    project_mode: str,
) -> tuple[dict[str, int], list[str]]:
    errors: list[str] = []
    stats = {"baseline": 0, "unchanged": 0, "changed_old": 0, "changed_new": 0, "change_rows": 0,
             "changed_subtitles": 0}
    try:
        baseline_entries = load_srt(baseline_path, "内容基线")
    except (OSError, UnicodeError, ValueError) as error:
        return stats, [str(error)]

    rem_dialogue = Counter(identity(item) for item in dialogue or [])
    baseline: list[Subtitle] = []
    for item in baseline_entries:
        key = identity(item)
        if item.role != ROLE_DESCRIPTION and rem_dialogue[key] > 0:
            rem_dialogue[key] -= 1
        elif item.role == ROLE_SUBTITLE:
            stats["changed_subtitles"] += 1
        else:
            baseline.append(item)
    stats["baseline"] = len(baseline)
    if not baseline:
        return stats, ["内容基线中没有可识别的画面口述"]

    if not change_audit_path.is_file():
        return stats, [f"找不到修订变更记录：{change_audit_path}"]
    try:
        source = change_audit_path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return stats, ["修订变更记录必须使用 UTF-8 编码"]
    reader = csv.DictReader(io.StringIO(source, newline=""))
    if reader.fieldnames != REVISION_CHANGE_HEADERS:
        return stats, [f"修订变更记录表头必须严格为：{','.join(REVISION_CHANGE_HEADERS)}"]
    rows = list(reader)
    stats["change_rows"] = len(rows)

    new_counter = Counter(identity(item) for item in descriptions)
    old_counter = Counter(identity(item) for item in baseline)
    unchanged_counter = new_counter & old_counter
    stats["unchanged"] = sum(unchanged_counter.values())

    rem_old = Counter(unchanged_counter)
    changed_old: list[Subtitle] = []
    for item in baseline:
        key = identity(item)
        if rem_old[key] > 0:
            rem_old[key] -= 1
        else:
            changed_old.append(item)

    rem_new = Counter(unchanged_counter)
    changed_new: list[Entry] = []
    for item in descriptions:
        key = identity(item)
        if rem_new[key] > 0:
            rem_new[key] -= 1
        else:
            changed_new.append(item)

    stats["changed_old"] = len(changed_old)
    stats["changed_new"] = len(changed_new)

    by_start = {item.start_ms: item for item in descriptions}
    changed_new_starts = {item.start_ms for item in changed_new}
    changed_old_starts = {item.start_ms for item in changed_old}
    claimed_old: set[int] = set()   # 变更记录里逐条写到的旧口述
    old_covering_ranges: list[tuple[int, int]] = []
    referenced_new: Counter[int] = Counter()
    seen_ids: set[str] = set()

    for index, row in enumerate(rows, 1):
        row_number = index + 1
        values = {header: (row.get(header) or "").strip() for header in REVISION_CHANGE_HEADERS}
        missing = [header for header, value in values.items() if not value]
        if missing:
            errors.append(f"修订变更记录第 {row_number} 行有空字段：{','.join(missing)}")

        chg_id = values["变更编号"]
        match = CHG_ID_RE.fullmatch(chg_id)
        if not match:
            errors.append(f"修订变更记录第 {row_number} 行：编号必须使用 CHG_0001 格式")
        elif int(match.group(1)) != index:
            errors.append(f"修订变更记录第 {row_number} 行：编号应为 CHG_{index:04d}")
        if chg_id in seen_ids:
            errors.append(f"修订变更记录第 {row_number} 行：编号 {chg_id} 重复")
        seen_ids.add(chg_id)

        change_type = values["变更类型"]
        if change_type not in REVISION_CHANGE_TYPES:
            errors.append(
                f"修订变更记录第 {row_number} 行：变更类型只能是{'／'.join(sorted(REVISION_CHANGE_TYPES))}"
            )

        try:
            range_start = timecode_to_ms(values["区间开始"])
        except ValueError as error:
            errors.append(f"修订变更记录第 {row_number} 行区间开始：{error}")
            range_start = -1
        try:
            range_end = timecode_to_ms(values["区间结束"])
        except ValueError as error:
            errors.append(f"修订变更记录第 {row_number} 行区间结束：{error}")
            range_end = -1
        if range_start >= 0 and range_end >= 0:
            if range_end <= range_start:
                errors.append(f"修订变更记录第 {row_number} 行：区间结束必须晚于区间开始")
            if range_end > program_end:
                errors.append(f"修订变更记录第 {row_number} 行变更区间越过节目终点")
            if change_type in {"改写", "拆分", "合并", "删除"}:
                old_covering_ranges.append((range_start, range_end))

        old_refs: set[int] = set()
        if change_type != "新增":
            for rt in extract_timecode_refs(values["旧基线时间范围"].replace(",", ".")):
                try:
                    old_refs.add(timecode_to_ms(rt))
                except ValueError as error:
                    errors.append(f"修订变更记录第 {row_number} 行旧基线时间范围 {rt}：{error}")
            old_refs &= changed_old_starts
            claimed_old |= old_refs

        if change_type == "删除":
            if values["新候选时间点"] != "不适用":
                errors.append(f"修订变更记录第 {row_number} 行：删除类型的新候选时间点须填“不适用”")
            if values["用户批准"] != "已批准":
                errors.append(f"修订变更记录第 {row_number} 行：删除旧基线条目必须获用户批准并填“已批准”")
        else:
            ref_texts = extract_timecode_refs(values["新候选时间点"])
            if not ref_texts:
                errors.append(f"修订变更记录第 {row_number} 行：{change_type}须列出至少一个新候选开始时间 HH:MM:SS.mmm")
            if change_type == "改写" and len(old_refs) > len(set(ref_texts)):
                errors.append(
                    f"修订变更记录第 {row_number} 行：写了 {len(old_refs)} 条旧口述，改后只有 {len(set(ref_texts))} 条。"
                    "并成一条的登记为合并，删掉的另记一行删除"
                )
            if change_type == "拆分" and len(set(ref_texts)) < 2:
                errors.append(f"修订变更记录第 {row_number} 行：拆分类型至少须对应 2 个新候选时间点")
            if change_type == "新增" and values["旧基线时间范围"] != "不适用":
                errors.append(f"修订变更记录第 {row_number} 行：基线外新增的旧基线时间范围须填“不适用”")
            for rt in sorted(set(ref_texts)):
                try:
                    ms = timecode_to_ms(rt)
                except ValueError as error:
                    errors.append(f"修订变更记录第 {row_number} 行新候选时间点 {rt}：{error}")
                    continue
                if ms not in by_start:
                    errors.append(f"修订变更记录第 {row_number} 行引用的时间点不是当前画面口述：{rt}")
                elif ms not in changed_new_starts:
                    errors.append(f"修订变更记录第 {row_number} 行：[{rt}] 与旧基线完全一致（未变动），无需记入变更记录")
                else:
                    referenced_new[ms] += 1
                    item = by_start[ms]
                    if range_start >= 0 and range_end >= 0:
                        if (item.end_ms <= range_start or item.start_ms >= range_end
                                or (project_mode == "patch" and not range_start <= item.start_ms < item.end_ms <= range_end)):
                            errors.append(f"修订变更记录第 {row_number} 行：[{rt}] 不在所声明的变更区间内")

        if values["变更内容与画面证据"] == "不适用" or values["原稿未录或变更理由"] == "不适用":
            errors.append(f"修订变更记录第 {row_number} 行：必须填写变更内容与画面证据及理由")
        if values["用户批准"] not in {"不需要", "已批准"}:
            errors.append(f"修订变更记录第 {row_number} 行：用户批准只能填写“不需要”或“已批准”")
        if values["复核结论"] != "通过":
            errors.append(f"修订变更记录第 {row_number} 行：复核结论必须为“通过”")

    unclaimed: list[Subtitle] = []
    for old_item in changed_old:
        covered = any(
            (r_start <= old_item.start_ms < old_item.end_ms <= r_end if project_mode == "patch"
             else old_item.start_ms < r_end and old_item.end_ms > r_start)
            for r_start, r_end in old_covering_ranges
        )
        if not covered:
            scope_hint = "（patch 模式严禁改动声明区间之外的旧条）" if project_mode == "patch" else ""
            errors.append(
                f"旧基线条目 [{ms_to_timecode(old_item.start_ms)}--{ms_to_timecode(old_item.end_ms)}]"
                f"“{old_item.text[:24]}”发生变动或缺失，但未在修订变更记录中声明{scope_hint}"
            )
        elif old_item.start_ms not in claimed_old:
            unclaimed.append(old_item)
    if unclaimed:
        errors.append(
            f"有 {len(unclaimed)} 条旧口述改动过或不见了，变更记录没有逐条写到："
            + "；".join(f"{ms_to_timecode(item.start_ms)}“{item.text[:16]}”" for item in unclaimed)
            + "。漏掉的补回稿子；确实改过的，把它的开始时间写进对应那行的“旧基线时间范围”"
        )

    for new_item in changed_new:
        count = referenced_new[new_item.start_ms]
        if count == 0:
            errors.append(f"新候选变动／新增条目 [{new_item.start_text}] 未在修订变更记录中登记证据")
        elif count > 1:
            errors.append(f"新候选变动／新增条目 [{new_item.start_text}] 在修订变更记录中被重复登记")

    return stats, errors


# 桌面版指定的结果文件名，后一个是以前的
RESULT_NAMES = ("成稿.srt", "结果.srt")


def validate_output_policy(
    output_dir: Path, export_kind: str, allow_external_candidate_output: bool
) -> list[str]:
    errors: list[str] = []
    resolved = output_dir.expanduser().resolve(strict=False)
    parts = {part.casefold() for part in resolved.parts}
    formal_names = {"交付", "正式交付", "delivery", "deliverables"}
    draft_names = {"草稿", "候选导出", "draft", "drafts"}
    if export_kind == "candidate":
        if parts & formal_names:
            errors.append("候选导出不得写入交付／正式交付目录")
        if not parts & draft_names and not allow_external_candidate_output:
            errors.append(
                "候选导出默认须位于工程的“候选导出”文件夹；经用户明确授权写入外部路径时请加 --allow-external-candidate-output（身份仍为候选）"
            )
    elif allow_external_candidate_output:
        errors.append("--allow-external-candidate-output 只适用于候选导出，不授予权威状态")
    return errors


def merged_gaps(
    occupied: list[Entry | Subtitle | MeasuredSpeech], program_end: int, minimum: int
) -> list[tuple[int, int]]:
    result: list[tuple[int, int]] = []
    cursor = 0
    for item in sorted(occupied, key=lambda entry: (entry.start_ms, entry.end_ms)):
        if item.start_ms >= program_end:
            break
        start = max(0, item.start_ms)
        end = min(program_end, item.end_ms)
        if start - cursor >= minimum:
            result.append((cursor, start))
        cursor = max(cursor, end)
    if program_end - cursor >= minimum:
        result.append((cursor, program_end))
    return result


def build_export_track(
    descriptions: list[Entry],
    dialogue: list[Subtitle] | None,
    include_dialogue: bool,
    export_dialogue: list[Subtitle] | None = None,
) -> list[Subtitle]:
    """类型只看来源：工作表是口述，对白轨是译文。"""
    items: list[Subtitle] = [Subtitle(d.start_ms, d.end_ms, d.text, ROLE_DESCRIPTION) for d in descriptions]
    if export_dialogue is not None:
        items.extend(replace(cue, role=ROLE_SUBTITLE) for cue in export_dialogue)
    elif include_dialogue and dialogue:
        items.extend(replace(cue, role=ROLE_SUBTITLE) for cue in dialogue)
    items.sort(key=lambda s: (s.start_ms, s.end_ms))
    return items


CONTINUE_TOLERANCE_MS = 20


def match_continuation(previous: list[Subtitle], track: list[Subtitle], cut: int):
    """Match a fixed prefix and uniquely timed manual entries, preserving original times."""
    prefix = [cue for cue in previous if cue.start_ms < cut]
    later = [cue for cue in previous if cue.start_ms >= cut]
    restored = {}
    problems = []

    def role_changed(old, new):
        return old.role is not None and new.role is not None and old.role != new.role

    def describe(cue):
        if cue is None:
            return "缺失"
        return f"{ms_to_timecode(cue.start_ms)}--{ms_to_timecode(cue.end_ms)} {cue.text[:60]!r}"

    def issue(reason, old, new):
        problems.append(f"{reason}。原稿 {describe(old)}，当前 {describe(new)}")

    for index, old in enumerate(prefix):
        if index >= len(track):
            issue("旧条目缺失", old, None)
            continue
        new = track[index]
        ds = new.start_ms - old.start_ms
        de = new.end_ms - old.end_ms
        if new.text != old.text:
            issue("正文或顺序不同", old, new)
        elif role_changed(old, new):
            issue("口述和对白译文放错了文件", old, new)
        elif max(abs(ds), abs(de)) > CONTINUE_TOLERANCE_MS:
            issue(f"时间偏差超限（起点 {ds:+d}ms，终点 {de:+d}ms）", old, new)
        elif ds or de:
            restored[identity(new)] = old

    # Tail additions can be interleaved with manual cues. Search both sides of
    # each original start so a cue shifted just before the cut can be restored.
    tail = track[len(prefix):]
    starts = [cue.start_ms for cue in tail]
    matched = set()
    last_index = -1
    for old in later:
        lo = bisect_left(starts, old.start_ms - CONTINUE_TOLERANCE_MS)
        hi = bisect_right(starts, old.start_ms + CONTINUE_TOLERANCE_MS)
        candidates = [j for j in range(lo, hi)
                      if tail[j].text == old.text
                      and abs(tail[j].end_ms - old.end_ms) <= CONTINUE_TOLERANCE_MS]
        if len(candidates) > 1:
            issue("续写区手工条目有多个匹配，不能确定对应关系", old, tail[candidates[0]])
            continue
        if not candidates:
            nearby = tail[max(0, lo-1):hi+1]
            nearest = min(nearby, key=lambda c: abs(c.start_ms-old.start_ms), default=None)
            if nearest is None:
                issue("续写区手工条目缺失", old, None)
            elif nearest.text != old.text:
                issue("续写区手工条目缺失或正文不同", old, nearest)
            else:
                ds, de = nearest.start_ms-old.start_ms, nearest.end_ms-old.end_ms
                issue(f"续写区时间偏差超限（起点 {ds:+d}ms，终点 {de:+d}ms）", old, nearest)
            continue
        index = candidates[0]
        new = tail[index]
        if index <= last_index:
            issue("续写区手工条目顺序变化或重复匹配", old, new)
            continue
        if role_changed(old, new):
            issue("口述和对白译文放错了文件", old, new)
            continue
        matched.add(index)
        last_index = index
        if new != old:
            restored[identity(new)] = old

    for index, cue in enumerate(tail):
        if cue.start_ms < cut and index not in matched:
            issue("续写起点前多出条目", None, cue)
    if problems:
        return {}, [f"续写校验发现 {len(problems)} 处差异，显示前 3 处", *problems[:3]]
    return restored, []


def restore_prefix_times(descriptions, dialogue, export_dialogue, restored):
    """Restore in memory before rechecking overlaps, timing audits and export."""
    def restore_entry(entry):
        old = restored.get(identity(entry))
        if old is None:
            return entry
        return replace(entry, start_ms=old.start_ms, end_ms=old.end_ms,
                       start_text=ms_to_timecode(old.start_ms), end_text=ms_to_timecode(old.end_ms),
                       duration_ms=old.end_ms-old.start_ms)

    def restore_track(track):
        if track is None:
            return None
        return [restored.get(identity(cue), cue) for cue in track]

    return [restore_entry(d) for d in descriptions], restore_track(dialogue), restore_track(export_dialogue)


def garbled_errors(track: list[Subtitle], kept: set[str]) -> list[str]:
    """中文写坏后会变成一串半角问号或替换符。现有稿子、修订基线里原有的条目（kept）不拦。"""
    errors = []
    for item in track:
        if item.text in kept:
            continue
        letters = re.sub(r"[\s，。！、：；“”‘’…,.!:;\"'-]", "", item.text)
        if "\ufffd" in item.text or "????" in item.text or re.fullmatch(r"\?{2,}", letters):
            errors.append(f"[{ms_to_timecode(item.start_ms)}] 文字变成了乱码：{item.text!r}。"
                          "请对照原字幕或草稿改回中文，用 UTF-8 保存后重新导出")
    return errors


def validate_export_track(track: list[Subtitle], program_end: int) -> list[str]:
    """Check the actual mixed SRT, including collisions within dialogue."""
    if not track:
        return ["最终字幕为空"]
    errors = []
    last_end = 0
    for index, cue in enumerate(track, 1):
        if 0 <= cue.start_ms < last_end:
            errors.append(f"导出轨第 {index} 条与前文重叠：{ms_to_timecode(cue.start_ms)}")
        if not 0 <= cue.start_ms < cue.end_ms <= program_end:
            errors.append(f"导出轨第 {index} 条时间无效或越过节目终点")
        if not cue.text.strip():
            errors.append(f"导出轨第 {index} 条正文为空")
        last_end = max(last_end, cue.end_ms)
    return errors


def report_visual_coverage(root: Path | None, end_ms: int, mode: str) -> None:
    """Report gaps in declared observation ranges. Cannot verify the observations."""
    if mode == "patch":
        print("VISUAL_RANGE_LOG=PATCH_ONLY")
        return
    notes = Layout(root).notes if root else None
    if not notes or not notes.is_file():
        print("VISUAL_RANGE_LOG=NOT_PROVIDED")
        return
    try:
        body = notes.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        print("VISUAL_RANGE_LOG=UNREADABLE")
        return
    section = notes_section(body, "覆盖与关键事件")
    spans = []
    for row in section.splitlines():
        cells = [c.strip() for c in row.strip().strip("|").split("|")]
        if len(cells) < 7 or not was_watched(cells[1]):
            continue
        try:
            start, end = map(timecode_to_ms, (x.strip() for x in cells[0].split("--")))
            if not 0 <= start < end <= end_ms:
                raise ValueError
        except ValueError:
            print(f"warning: 核查时间范围无效：{cells[0]}", file=sys.stderr)
            continue
        spans.append(Subtitle(start, end, cells[1]))
    print(f"VISUAL_RANGE_LOG={len(spans)}")
    for start, end in merged_gaps(spans, end_ms, 1):
        print(f"UNLOGGED_VISUAL_RANGE={ms_to_timecode(start)}--{ms_to_timecode(end)}")


def backup_output(path: Path, folder: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"拒绝替换链接：{path}")
    if not path.exists():
        return
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = folder / f"{path.stem}.backup-{stamp}{path.suffix}"
    with path.open("rb") as src, backup.open("xb") as dest:
        shutil.copyfileobj(src, dest)
    if sha256(backup) != sha256(path):
        raise OSError(f"备份校验失败：{path}")
    print(f"BACKUP_SAVED={backup}")


def publish_outputs(track, output_dir, basename, export_lrc, digits, project_root):
    """Verify the complete requested formats before replacing any previous output."""
    output_dir.mkdir(parents=True, exist_ok=True)
    backups = Layout(project_root).backups if project_root else output_dir / "历史备份"
    with work_dir(output_dir) as tmp:
        srt, lrc = write_and_verify_outputs(track, Path(tmp), basename, export_lrc, digits)
        files = [lrc, srt] if lrc else [srt]
        for file in files:
            backup_output(output_dir / file.name, backups)
        for file in files:
            file.replace(output_dir / file.name)
        return output_dir / srt.name, (output_dir / lrc.name if lrc else None)


def sync_adjacent(srt: Path, root: Path | None, config: dict) -> None:
    if not root or not config.get("source_media"):
        raise ValueError("缺少项目或原片路径")
    media = Path(config["source_media"])
    dest = media.with_suffix(".srt")
    if dest == media or dest.is_symlink() or not media.is_file():
        raise ValueError(f"原片缺失或同步目标不安全：{dest}")
    layout = Layout(root)
    state = layout.adjacent_state
    expected = state.read_text(encoding="ascii").strip() if state.exists() else config.get("initial_adjacent_sha256")
    digest = sha256(srt)
    current = sha256(dest) if dest.exists() else None
    if current != digest:
        if current != expected:
            raise ValueError(f"原片旁字幕与记录不符，保留外部更改：{dest}")
        with work_dir(dest.parent) as tmp:
            staged = Path(tmp) / dest.name
            shutil.copyfile(srt, staged)
            if sha256(staged) != digest:
                raise OSError("同步副本校验失败")
            backup_output(dest, layout.backups)
            if (sha256(dest) if dest.exists() else None) != current:
                raise ValueError("备份期间目标发生变化，已停止同步")
            staged.replace(dest)
    state.write_text(digest, encoding="ascii")
    print(f"SYNCED_ADJACENT_SRT={dest}")


def write_and_verify_outputs(
    track: list[Subtitle], output_dir: Path, basename: str, export_lrc: bool, digits: int
) -> tuple[Path, Path | None]:
    output_dir.mkdir(parents=True, exist_ok=True)
    srt_path = output_dir / f"{basename}.srt"
    # 只有口述的稿子不加标记，和以前逐字节一致。
    marked = any(item.role == ROLE_SUBTITLE for item in track)

    def marker(item: Subtitle) -> str:
        return ROLE_MARKERS[item.role or ROLE_DESCRIPTION] if marked else ""

    with srt_path.open("w", newline="", encoding="utf-8-sig") as handle:
        for index, item in enumerate(track, 1):
            text = item.text.replace("\n", "\r\n")
            handle.write(
                f"{index}\r\n{ms_to_srt(item.start_ms)} --> {ms_to_srt(item.end_ms)}{marker(item)}\r\n{text}\r\n\r\n"
            )
    if srt_path.read_bytes()[:3] != b"\xef\xbb\xbf":
        raise ValueError(f"导出 SRT 缺少 UTF-8 BOM：{srt_path}")
    exported_srt = load_srt(srt_path, "导出 SRT")
    if [identity(i) for i in exported_srt] != [identity(i) for i in track]:
        raise ValueError("导出后回读 SRT 与混轨结果不一致")
    if [i.role for i in exported_srt] != [(i.role or ROLE_DESCRIPTION) if marked else None for i in track]:
        raise ValueError("导出后回读 SRT 的条目类型不一致")

    lrc_path: Path | None = None
    if export_lrc:
        lrc_path = output_dir / f"{basename}.lrc"
        seen_ts: set[str] = set()
        lrc_lines: list[str] = []
        for item in track:
            ts = ms_to_lrc(item.start_ms, digits)
            if ts in seen_ts:
                raise ValueError(f"LRC 时间戳转换后重复：{ts}")
            seen_ts.add(ts)
            lrc_lines.append(ts + marker(item) + item.text.replace("\n", "；"))
        with lrc_path.open("w", newline="", encoding="utf-8-sig") as handle:
            handle.write("\r\n".join(lrc_lines) + "\r\n")
        if lrc_path.read_bytes()[:3] != b"\xef\xbb\xbf":
            raise ValueError(f"导出 LRC 缺少 UTF-8 BOM：{lrc_path}")
        read_back = lrc_path.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").splitlines()
        if len(read_back) != len(track):
            raise ValueError(f"导出后回读 LRC 条目数不一致：应为 {len(track)}，实际 {len(read_back)}")
        for idx, (line, item) in enumerate(zip(read_back, track), 1):
            m = LRC_LINE_RE.fullmatch(line)
            if not m or int(m.group(2)) >= 60 or len(m.group(3)) != digits:
                raise ValueError(f"导出后 LRC 第 {idx} 行格式或时间戳错误")
            if f"[{m.group(1)}:{m.group(2)}.{m.group(3)}]" != ms_to_lrc(item.start_ms, digits) or m.group(4) != marker(item) + item.text.replace("\n", "；"):
                raise ValueError(f"导出后 LRC 第 {idx} 行与混轨结果不一致")
    return srt_path, lrc_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_csv", nargs="?", type=Path, help="纯画面口述 CSV（使用 --project-dir 时可省略）")
    parser.add_argument("--project-dir", type=Path, help="项目目录；自动加载其中的项目配置.json")
    parser.add_argument("--config", type=Path, help="显式指定项目配置 JSON 路径")
    parser.add_argument("--output-dir", type=Path, help="导出目录")
    parser.add_argument("--export-basename", help="导出文件名前缀（默认按项目片名）")
    parser.add_argument("--program-end", help="节目硬终点 HH:MM:SS.mmm")
    parser.add_argument("--project-mode", choices=("new", "revision", "patch"))
    parser.add_argument("--dialogue-srt", type=Path, help="全片校对字幕 SRT（用于空档避让与防撞）")
    parser.add_argument(
        "--export-dialogue-srt",
        type=Path,
        help="中外混语片专用：仅用于导出混轨的外文对白中文字幕 SRT（全量避让仍以 --dialogue-srt 为准）",
    )
    include_group = parser.add_mutually_exclusive_group()
    include_group.add_argument("--include-dialogue", dest="include_dialogue", action="store_true", default=None)
    include_group.add_argument("--no-include-dialogue", dest="include_dialogue", action="store_false")
    lrc_group = parser.add_mutually_exclusive_group()
    lrc_group.add_argument("--export-lrc", dest="export_lrc", action="store_true", default=None)
    lrc_group.add_argument("--no-lrc", dest="export_lrc", action="store_false")
    parser.add_argument("--exception-audit", type=Path)
    parser.add_argument("--sound-audit", type=Path)
    parser.add_argument("--reading-audit", type=Path)
    parser.add_argument("--baseline-srt", type=Path)
    parser.add_argument("--revision-change-audit", type=Path)
    parser.add_argument("--long-gap-ms", type=int)
    parser.add_argument("--reading-buffer-ms", type=int)
    parser.add_argument("--ref-cps", type=float, default=DEFAULT_LINT_REF_CPS,
                        help="最终字幕朗读时长估算参考语速，仅提醒")
    parser.add_argument("--max-sync-advance-ms", type=int)
    parser.add_argument("--long-cue-warning-ms", type=int)
    parser.add_argument("--long-cue-max-ms", type=int)
    parser.add_argument("--dialogue-guard-ms", type=int)
    parser.add_argument("--lrc-fraction-digits", type=int, choices=(2, 3), default=3)
    parser.add_argument("--export-kind", choices=("final", "candidate", "authoritative"), default="final")
    parser.add_argument("--user-acceptance-record", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--allow-external-candidate-output", action="store_true")
    sync = parser.add_mutually_exclusive_group()
    sync.add_argument("--no-sync-to-source-dir", dest="sync_to_source_dir", action="store_false")
    sync.add_argument(
        "--sync-to-source-dir", default=None,
        action="store_true",
        help="经用户授权后，每次导出同步复制为原片旁同名 SRT（覆盖前自动备份旧版到工程的历史备份）",
    )
    parser.set_defaults(sync_to_source_dir=None)
    parser.add_argument("--continue-srt", type=Path, help="续写任务给出的现有完整稿，检查人工条目是否保留")
    parser.add_argument("--continue-from", help="前后已有条目正文与顺序不变，首尾时间各容差 20ms 后恢复原值，手写条目须唯一匹配")
    parser.add_argument("--desktop-result", type=Path,
                        help="仅限桌面任务完成时，校验后写入调用方指定的结果文件，关闭同名同步和 LRC")
    parser.add_argument("--compact", action="store_true", help="只列出最长的五个空隙与五个估算超时，保留全部错误")
    args = parser.parse_args(argv)
    if not 0 < args.ref_cps < float("inf"):
        parser.error("--ref-cps 必须是正的有限数值")

    config: dict = {}
    project_root: Path | None = None
    if args.config or args.project_dir:
        config_path = args.config if args.config else Layout(args.project_dir).config
        try:
            config = load_project_config(config_path)
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        project_root = (
            args.project_dir.expanduser().resolve(strict=False)
            if args.project_dir
            else config_root(config_path)
        )

    def cfg_path(cli_val: Path | None, key: str) -> Path | None:
        if cli_val is not None:
            return cli_val
        if project_root is not None and config.get(key):
            return resolve_project_path(project_root, str(config[key]))
        return None

    if (args.continue_srt is None) != (args.continue_from is None):
        parser.error("--continue-srt 与 --continue-from 必须配套使用")
    if args.desktop_result is not None:
        result = args.desktop_result.expanduser()
        if not project_root or result.name not in RESULT_NAMES or result.is_symlink():
            parser.error("--desktop-result 需要工程和桌面指定的结果文件路径")
        workspace = result.parent.resolve()
        if workspace not in (project_root, project_root.parent) or args.output_dir is not None or args.export_kind == "candidate":
            parser.error("桌面结果须位于工程文件夹或它的上一层，使用默认导出位置")
        if args.sync_to_source_dir or args.export_lrc:
            parser.error("桌面结果不能同时开启原片旁同步或 LRC")
        result = workspace / result.name
        args.sync_to_source_dir = False
        args.export_lrc = False

    direct = args.desktop_result is not None and not Layout(project_root).old
    input_csv = cfg_path(args.input_csv, "working_csv")
    output_dir = cfg_path(args.output_dir, "default_candidate_output_dir")
    if args.export_kind != "candidate" and args.output_dir is None and project_root is not None:
        output_dir = Layout(project_root).delivery
    export_basename = args.export_basename or config.get("export_basename") or "口述影像"
    program_end_str = args.program_end or config.get("program_end")
    project_mode = args.project_mode or config.get("project_mode") or "new"
    include_dialogue = (
        args.include_dialogue
        if args.include_dialogue is not None
        else bool(config.get("include_dialogue", False))
    )
    export_lrc = (
        args.export_lrc
        if args.export_lrc is not None
        else bool(config.get("export_lrc", False))
    )
    dialogue_srt = cfg_path(args.dialogue_srt, "dialogue_srt")
    export_dialogue_srt = cfg_path(args.export_dialogue_srt, "export_dialogue_srt")
    exception_audit = cfg_path(args.exception_audit, "exception_audit")
    sound_audit = cfg_path(args.sound_audit, "sound_audit")
    # 这两份记录有内容才建：配置里写着、还没有文件的，就是没有记录。命令里指定的仍要存在
    if args.exception_audit is None and exception_audit is not None and not exception_audit.exists():
        exception_audit = None
    if args.sound_audit is None and sound_audit is not None and not sound_audit.exists():
        sound_audit = None
    reading_audit = cfg_path(args.reading_audit, "reading_audit")
    baseline_srt = cfg_path(args.baseline_srt, "baseline_srt")
    revision_change_audit = cfg_path(args.revision_change_audit, "revision_change_audit")
    long_gap_ms = args.long_gap_ms if args.long_gap_ms is not None else int(config.get("long_gap_ms", DEFAULT_LONG_GAP_MS))
    reading_buffer_ms = args.reading_buffer_ms if args.reading_buffer_ms is not None else int(config.get("reading_buffer_ms", DEFAULT_READING_BUFFER_MS))
    max_sync_advance_ms = args.max_sync_advance_ms if args.max_sync_advance_ms is not None else int(config.get("max_sync_advance_ms", DEFAULT_MAX_SYNC_ADVANCE_MS))
    long_cue_warning_ms = args.long_cue_warning_ms if args.long_cue_warning_ms is not None else int(config.get("long_cue_warning_ms", DEFAULT_LONG_CUE_WARNING_MS))
    long_cue_max_ms = args.long_cue_max_ms if args.long_cue_max_ms is not None else int(config.get("long_cue_max_ms", DEFAULT_LONG_CUE_MAX_MS))
    dialogue_guard_ms = args.dialogue_guard_ms if args.dialogue_guard_ms is not None else int(config.get("dialogue_guard_ms", DEFAULT_DIALOGUE_GUARD_MS))

    errors: list[str] = []
    warnings: list[str] = []

    if input_csv is None:
        errors.append("缺少纯画面口述工作表（请传入 input_csv 或使用 --project-dir）")
    if output_dir is None:
        errors.append("缺少导出目录（请传入 --output-dir 或使用 --project-dir）")
    if not program_end_str:
        errors.append("缺少节目硬终点（请传入 --program-end 或在项目配置中设置 program_end）")
    if include_dialogue and dialogue_srt is None:
        errors.append("开启了双轨混轨（include_dialogue），必须提供校对字幕 --dialogue-srt")
    if include_dialogue and export_dialogue_srt is not None:
        errors.append(
            "不能同时开启全量对白混轨（--include-dialogue）和选择性外文对白混轨（--export-dialogue-srt）；"
            "中外混语片请关闭 include_dialogue，仅通过 --export-dialogue-srt 导出外文对白"
        )

    if reading_buffer_ms < 0 or dialogue_guard_ms < 0:
        errors.append("--reading-buffer-ms 与 --dialogue-guard-ms 不能为负数")
    for label, value in {
        "--long-gap-ms": long_gap_ms,
        "--max-sync-advance-ms": max_sync_advance_ms,
        "--long-cue-warning-ms": long_cue_warning_ms,
        "--long-cue-max-ms": long_cue_max_ms,
    }.items():
        if value <= 0:
            errors.append(f"{label} 必须大于 0")
    if long_cue_warning_ms >= long_cue_max_ms:
        errors.append("--long-cue-warning-ms 必须小于 --long-cue-max-ms")

    if output_dir is not None:
        errors.extend(validate_output_policy(output_dir, args.export_kind, args.allow_external_candidate_output))

    if project_mode in {"revision", "patch"}:
        if baseline_srt is None:
            errors.append(f"{project_mode} 模式必须提供 --baseline-srt")
        if revision_change_audit is None:
            errors.append(f"{project_mode} 模式必须提供 --revision-change-audit")
    else:
        if baseline_srt is not None or revision_change_audit is not None:
            errors.append("new 模式不得使用修订基线或变更台账；请改用 --project-mode revision 或 patch")

    descriptions: list[Entry] = []
    if input_csv is not None:
        descriptions, load_errors = load_working_csv(input_csv)
        errors.extend(load_errors)

    dialogue: list[Subtitle] | None = None
    if dialogue_srt is not None:
        try:
            dialogue = load_srt(dialogue_srt, "校对字幕")
        except (OSError, UnicodeError, ValueError) as error:
            errors.append(str(error))

    export_dialogue: list[Subtitle] | None = None
    if export_dialogue_srt is not None:
        try:
            export_dialogue = load_srt(export_dialogue_srt, "外文对白字幕", allow_empty=True)
            if not export_dialogue:
                warnings.append("外文对白字幕为空，本次导出仅包含纯画面口述")
        except (OSError, UnicodeError, ValueError) as error:
            errors.append(str(error))


    program_end: int | None = None
    if program_end_str:
        try:
            program_end = timecode_to_ms(str(program_end_str))
            if program_end <= 0:
                errors.append("节目终点必须晚于 00:00:00.000")
                program_end = None
        except ValueError as error:
            errors.append(f"节目终点：{error}")

    if args.continue_srt is not None and program_end is not None and not errors:
        try:
            cut = timecode_to_ms(args.continue_from)
            if not 0 <= cut <= program_end:
                raise ValueError("续写起点越界")
            previous = load_srt(args.continue_srt, "现有稿子", allow_empty=True)
            initial = build_export_track(descriptions, dialogue, include_dialogue, export_dialogue)
            restored, issues = match_continuation(previous, initial, cut)
            errors.extend(issues)
            if restored:
                descriptions, dialogue, export_dialogue = restore_prefix_times(
                    descriptions, dialogue, export_dialogue, restored)
                print(f"CONTINUE_TIMES_RESTORED={len(restored)}")
        except (OSError, ValueError) as error:
            errors.append(str(error))

    avoid_dialogue = merge_dialogue_tracks(dialogue, export_dialogue)
    if program_end is not None:
        for item in descriptions:
            if item.end_ms > program_end:
                errors.append(f"第 {item.row} 行 [{item.start_text}] 越过节目终点 {program_end_str}")

    errors.extend(validate_pure_descriptions(descriptions, avoid_dialogue))
    errors.extend(validate_description_overlaps(descriptions))
    rate_errors, rate_metrics = validate_reading_rates(descriptions)
    errors.extend(rate_errors)

    exception_rows = 0
    approved_voice_press: dict[int, tuple[int, int]] = {}
    approved_longs: set[int] = set()
    max_advance = 0
    max_delay = 0
    if exception_audit is not None and program_end is not None:
        (
            exception_rows,
            approved_voice_press,
            approved_longs,
            max_advance,
            max_delay,
            exc_errors,
            exc_warnings,
        ) = validate_exception_audit(
            exception_audit, program_end, descriptions, avoid_dialogue, max_sync_advance_ms
        )
        errors.extend(exc_errors)
        warnings.extend(exc_warnings)

    gran_errors, gran_warnings, approved_long_used = validate_cue_granularity(
        descriptions, approved_longs, long_cue_warning_ms, long_cue_max_ms
    )
    errors.extend(gran_errors)
    warnings.extend(gran_warnings)

    if avoid_dialogue is not None:
        sep_errors, sep_warnings = validate_dialogue_display_separation(
            descriptions, avoid_dialogue, approved_voice_press, dialogue_guard_ms
        )
        errors.extend(sep_errors)
        warnings.extend(sep_warnings)

    sound_rows = 0
    if sound_audit is not None and program_end is not None:
        sound_rows, snd_errors = validate_sound_audit(sound_audit, program_end, descriptions)
        errors.extend(snd_errors)

    reading_rows = 0
    measured_occupancy: list[MeasuredSpeech] | None = None
    if reading_audit is not None and program_end is not None:
        reading_rows, measured_occupancy, read_errors = validate_reading_audit(
            reading_audit,
            descriptions,
            avoid_dialogue,
            approved_voice_press,
            program_end,
            reading_buffer_ms,
        )
        errors.extend(read_errors)

    rev_stats: dict[str, int] | None = None
    if project_mode in {"revision", "patch"} and baseline_srt and revision_change_audit and program_end is not None:
        if baseline_srt.is_file() and config.get("baseline_sha256") and sha256(baseline_srt) != config["baseline_sha256"]:
            errors.append("修订基线已被替换或修改，请核对原始版本")
        rev_stats, rev_errors = validate_revision_changes(
            revision_change_audit,
            baseline_srt,
            descriptions,
            avoid_dialogue,
            program_end,
            project_mode,
        )
        errors.extend(rev_errors)
        if rev_stats["changed_subtitles"]:
            warnings.append(f"旧稿中有 {rev_stats['changed_subtitles']} 条对白译文已改动或缺失，请确认是本次要求的修改")

    export_track = build_export_track(descriptions, dialogue, include_dialogue, export_dialogue)
    kept_texts: set[str] = set()
    for old in (args.continue_srt, baseline_srt):
        if old is not None and old.is_file():
            try:
                kept_texts.update(item.text for item in load_srt(old, "现有稿子", allow_empty=True))
            except (OSError, UnicodeError, ValueError):
                pass   # 读不出来的原因前面已经报过
    errors.extend(garbled_errors(export_track, kept_texts))
    if program_end is not None:
        errors.extend(validate_export_track(export_track, program_end))
    if not export_basename or Path(export_basename).name != export_basename or ":" in export_basename:
        errors.append("导出前缀必须是文件名，不得包含目录或盘符")
    if output_dir is not None:
        target = result if direct else (output_dir / f"{export_basename}.srt").resolve()
        if args.desktop_result and not direct and not target.is_relative_to(project_root):
            errors.append("桌面版导出路径超出工程")
        for protected in (baseline_srt, dialogue_srt, export_dialogue_srt, input_csv, args.continue_srt):
            if protected and (target == protected.resolve() or (args.desktop_result and result == protected.resolve())):
                errors.append(f"不能覆盖输入或基线：{target}")
        if args.desktop_result and config.get("source_media") and workspace == Path(config["source_media"]).resolve().parent:
            errors.append("工作区与视频目录应分离")
        if config.get("source_media") and target == Path(config["source_media"]).with_suffix(".srt").resolve():
            errors.append("原片旁同名文件请使用同步选项，不能直接指定为导出目标")

    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        print(f"validation failed with {len(errors)} error(s)", file=sys.stderr)
        return 1

    assert output_dir is not None and program_end is not None
    report_visual_coverage(project_root, program_end, project_mode)
    risks = timing_risks(export_track, avoid_dialogue, program_end, args.ref_cps)
    print(f"ESTIMATED_WINDOW_OVERRUNS={len(risks)}")
    print(f"ESTIMATED_RISK={risk_summary(risks)}")
    for risk in [r for r in risks if r.intrusion_ms][:5 if args.compact else 20]:
        print(f"ESTIMATED_OVERRUN={ms_to_timecode(risk.cue.start_ms)} +{risk.display_ms}ms "
              f"{risk.level} {risk.boundary}侵入={risk.intrusion_ms}ms")
    try:
        if direct:   # 现在的工程不另存一份，写好、回读无误后直接放到结果文件
            with work_dir(workspace) as tmp:
                staged, lrc_path = write_and_verify_outputs(
                    export_track, Path(tmp), export_basename, False, args.lrc_fraction_digits)
                staged.replace(result)
            srt_path = result
            print(f"DESKTOP_RESULT={result}")
        else:
            srt_path, lrc_path = publish_outputs(
                export_track, output_dir, export_basename, export_lrc, args.lrc_fraction_digits, project_root
            )
    except (OSError, UnicodeError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    if args.desktop_result and not direct:
        try:
            # The bridge watches this exact path. A partial copy must never look finished.
            with work_dir(workspace) as tmp:
                staged = Path(tmp) / "checked.tmp"
                shutil.copyfile(srt_path, staged)
                if sha256(staged) != sha256(srt_path):
                    raise ValueError("结果副本回读不一致")
                staged.replace(result)
            print(f"DESKTOP_RESULT={result}")
        except (OSError, ValueError) as error:
            print(f"error: 写入桌面结果失败：{error}", file=sys.stderr)
            return 1

    hard_occupied: list[Entry | Subtitle | MeasuredSpeech] = list(descriptions)
    if avoid_dialogue is not None:
        hard_occupied.extend(avoid_dialogue)
    hard_gaps = merged_gaps(hard_occupied, program_end, long_gap_ms)

    effective_gaps: list[tuple[int, int]] | None = None
    if measured_occupancy is not None:
        eff_occupied: list[Entry | Subtitle | MeasuredSpeech] = list(measured_occupancy)
        if avoid_dialogue is not None:
            eff_occupied.extend(avoid_dialogue)
        effective_gaps = merged_gaps(eff_occupied, program_end, long_gap_ms)

    mixed_on_export = bool(export_dialogue) if export_dialogue is not None else bool(include_dialogue and dialogue)
    print(f"PROJECT_MODE={project_mode.upper()}")
    if project_mode == "patch":
        print("SCOPE=PATCH_TARGETED_ONLY")
        print("FULL_FILM_SCAN=NOT_PERFORMED")
    print(f"DESCRIPTIONS={len(descriptions)}")
    print(f"DIALOGUE_TRACK={len(avoid_dialogue) if avoid_dialogue is not None else 0}")
    if export_dialogue is not None:
        print("EXPORT_DIALOGUE_MODE=FOREIGN_ONLY")
        print(f"EXPORT_DIALOGUE_TRACK={len(export_dialogue)}")
    print(f"MIXED_DIALOGUE_ON_EXPORT={1 if mixed_on_export else 0}")
    print(f"TOTAL_EXPORTED={len(export_track)}")
    subtitles = sum(cue.role == ROLE_SUBTITLE for cue in export_track)
    print(f"CUE_ROLES=description:{len(export_track) - subtitles},subtitle:{subtitles}" if subtitles else "CUE_ROLES=NONE")
    print("SRT_DISPLAY_OVERLAP=0")
    print(f"APPROVED_VOICE_PRESS_DIALOGUE={len(approved_voice_press)}")
    print(f"APPROVED_LONG_CUES={len(approved_long_used)}")
    print(f"READING_DENSITY_MAX_OBSERVED={max((m.rate for m in rate_metrics), default=0.0):.3f}")
    print(f"EXCEPTION_AUDIT_ROWS={exception_rows}")
    print(f"SYNC_MAX_APPROVED_ADVANCE_MS={max_advance}")
    print(f"SYNC_MAX_APPROVED_DELAY_MS={max_delay}")
    print(f"SOUND_AUDIT_ROWS={sound_rows}")
    print(f"HARD_WINDOW_GAPS_GE_{long_gap_ms}MS={len(hard_gaps)}")
    def display_gaps(gaps):
        if not args.compact:
            return gaps
        return sorted(gaps, key=lambda pair: pair[1] - pair[0], reverse=True)[:5]

    for start, end in display_gaps(hard_gaps):
        print(f"HARD_WINDOW_GAP {ms_to_srt(start)} --> {ms_to_srt(end)} ({(end - start) / 1000:.3f}s)")
    if effective_gaps is None:
        print("MEASURED_READING_OCCUPANCY=NOT_PROVIDED")
        print("EFFECTIVE_UNUSED_GAPS=NOT_CALCULATED")
    else:
        print(f"MEASURED_READING_OCCUPANCY=COMPLETE ({reading_rows} rows)")
        print(f"EFFECTIVE_UNUSED_GAPS_GE_{long_gap_ms}MS={len(effective_gaps)}")
        for start, end in display_gaps(effective_gaps):
            print(f"EFFECTIVE_GAP {ms_to_srt(start)} --> {ms_to_srt(end)} ({(end - start) / 1000:.3f}s)")
    if rev_stats is not None:
        print(f"BASELINE_DESCRIPTIONS={rev_stats['baseline']}")
        print(f"BASELINE_UNCHANGED_AUTO_VERIFIED={rev_stats['unchanged']}")
        print(f"BASELINE_CHANGED_OLD={rev_stats['changed_old']}")
        print(f"CANDIDATE_CHANGED_OR_ADDED={rev_stats['changed_new']}")
        print(f"REVISION_CHANGE_ROWS={rev_stats['change_rows']}")
    print("SRT_VERIFIED=1")
    print(f"LRC_EXPORTED={1 if lrc_path is not None else 0}")
    print("UTF8_BOM=1")
    print(f"EXPORT_KIND={args.export_kind.upper()}")
    if args.export_kind == "candidate":
        print("AUTHORITY_STATUS=CANDIDATE")
    else:
        print("AUTHORITY_STATUS=FINAL_SRT")
    print(f"exported SRT={srt_path}")
    if lrc_path is not None:
        print(f"exported LRC={lrc_path}")

    key = "sync_candidate_to_source_dir" if args.export_kind == "candidate" else "sync_delivery_to_source_dir"
    sync_enabled = args.sync_to_source_dir if args.sync_to_source_dir is not None else config.get(key, False)
    if sync_enabled:
        try:
            sync_adjacent(srt_path, project_root, config)
        except (OSError, ValueError) as error:
            print(f"warning: 工程内导出已完成，同名同步未完成：{error}", file=sys.stderr)
            print("SYNC_STATUS=SKIPPED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
