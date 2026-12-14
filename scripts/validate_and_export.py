#!/usr/bin/env python3
"""Validate pure-description track, auto-mix dialogue track on export, and verify SRT / optional LRC."""

from __future__ import annotations

import argparse
import csv
import io
import shutil
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    ACCEPTANCE_HEADERS,
    ACCEPT_ID_RE,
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
    reading_units,
    resolve_project_path,
    sha256,
    timecode_to_ms,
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
                "对白请放在核准对白字幕.srt，导出时会自动混轨"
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
                errors.append(
                    f"第 {item.row} 行 [{item.start_text}] 窗口长达 {item.duration_ms / 1000:.3f} 秒，"
                    f"超过内部可配置的 {maximum_ms / 1000:g} 秒阻断线；不同动作节拍须拆条，"
                    "或于同步与例外台账登记“获批超长画面”"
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
    approved_voice_press_starts: set[int],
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
                                f"已批准语音轻压对白 [{item.start_text}]：显示在距下句对白 {gap}ms 前安全结束（防重读）"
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
) -> tuple[int, set[int], set[int], int, int, list[str], list[str]]:
    """Validate timestamp-anchored sync/exception records. Empty table is valid."""
    errors: list[str] = []
    warnings: list[str] = []
    approved_voice_press: set[int] = set()
    approved_longs: set[int] = set()
    if not path.is_file():
        return 0, approved_voice_press, approved_longs, 0, 0, [f"找不到同步与例外台账：{path}"], warnings
    try:
        source = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return 0, approved_voice_press, approved_longs, 0, 0, ["同步与例外台账必须使用 UTF-8 编码"], warnings
    reader = csv.DictReader(io.StringIO(source, newline=""))
    if reader.fieldnames != EXCEPTION_HEADERS:
        return (
            0,
            approved_voice_press,
            approved_longs,
            0,
            0,
            [f"同步与例外台账表头必须严格为：{','.join(EXCEPTION_HEADERS)}"],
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
            errors.append(f"同步与例外台账第 {row_number} 行有空字段：{','.join(missing)}")

        exc_id = values["例外编号"]
        match = EXC_ID_RE.fullmatch(exc_id)
        if not match:
            errors.append(f"同步与例外台账第 {row_number} 行：编号必须使用 EXC_0001 格式")
        elif int(match.group(1)) != index:
            errors.append(f"同步与例外台账第 {row_number} 行：编号应为 EXC_{index:04d}")
        if exc_id in seen_ids:
            errors.append(f"同步与例外台账第 {row_number} 行：编号 {exc_id} 重复")
        seen_ids.add(exc_id)

        item: Entry | None = None
        try:
            ref_ms = timecode_to_ms(values["口述开始时间"])
            item = by_start.get(ref_ms)
            if item is None:
                errors.append(f"同步与例外台账第 {row_number} 行：找不到开始时间为 {values['口述开始时间']} 的画面口述")
        except ValueError as error:
            errors.append(f"同步与例外台账第 {row_number} 行口述开始时间：{error}")
            ref_ms = -1

        exc_type = values["例外类型"]
        if exc_type not in EXCEPTION_TYPES:
            errors.append(
                f"同步与例外台账第 {row_number} 行：例外类型只能是{'／'.join(sorted(EXCEPTION_TYPES))}"
            )
        elif ref_ms >= 0:
            pair = (ref_ms, exc_type)
            if pair in seen_pairs:
                errors.append(f"同步与例外台账第 {row_number} 行：[{values['口述开始时间']}] 的 {exc_type} 重复登记")
            seen_pairs.add(pair)

        if values["批准来源"] == "不适用" or values["理由与画面证据"] == "不适用":
            errors.append(f"同步与例外台账第 {row_number} 行：例外条目必须写明批准来源和理由与画面证据")

        if item is not None and exc_type in {"获批提前", "获批延后补述"}:
            try:
                visual_start = timecode_to_ms(values["真实画面开始"])
            except ValueError as error:
                errors.append(f"同步与例外台账第 {row_number} 行真实画面开始：{error}")
                visual_start = -1
            try:
                visual_end = timecode_to_ms(values["真实画面结束"])
            except ValueError as error:
                errors.append(f"同步与例外台账第 {row_number} 行真实画面结束：{error}")
                visual_end = -1
            try:
                offset_ms = int(values["偏移毫秒"])
                if offset_ms <= 0:
                    raise ValueError
            except ValueError:
                errors.append(f"同步与例外台账第 {row_number} 行：偏移毫秒必须为正整数")
                offset_ms = -1

            if visual_start >= 0 and visual_end >= 0:
                if visual_end <= visual_start:
                    errors.append(f"同步与例外台账第 {row_number} 行：真实画面结束必须晚于开始")
                if visual_end > program_end:
                    errors.append(f"同步与例外台账第 {row_number} 行真实画面越过节目终点")

            if exc_type == "获批提前" and visual_start >= 0:
                actual_advance = visual_start - item.start_ms
                maximum_advance = max(maximum_advance, max(0, actual_advance))
                if actual_advance <= 0:
                    errors.append(f"同步与例外台账第 {row_number} 行：[{item.start_text}] 标为获批提前，但触发点未早于画面开始")
                elif offset_ms >= 0 and offset_ms != actual_advance:
                    errors.append(f"同步与例外台账第 {row_number} 行：提前偏移应为 {actual_advance} 毫秒")
                if values["合法空档开始"] != "不适用":
                    errors.append(f"同步与例外台账第 {row_number} 行：获批提前的合法空档开始须填“不适用”")
                if actual_advance > max_advance_ms:
                    warnings.append(
                        f"已逐条批准超默认上限提前 [{item.start_text}]：提前 {actual_advance} 毫秒"
                        f"（默认参考上限 {max_advance_ms} 毫秒；批准来源：{values['批准来源']}）"
                    )

            elif exc_type == "获批延后补述" and visual_start >= 0 and visual_end >= 0:
                actual_delay = item.start_ms - visual_end
                maximum_delay = max(maximum_delay, max(0, actual_delay))
                if actual_delay <= 0:
                    errors.append(f"同步与例外台账第 {row_number} 行：[{item.start_text}] 标为获批延后补述，但触发点未晚于真实画面结束")
                elif offset_ms >= 0 and offset_ms != actual_delay:
                    errors.append(f"同步与例外台账第 {row_number} 行：延后偏移应为 {actual_delay} 毫秒")
                try:
                    legal_gap_start = timecode_to_ms(values["合法空档开始"])
                except ValueError as error:
                    errors.append(f"同步与例外台账第 {row_number} 行合法空档开始：{error}")
                    legal_gap_start = -1
                if legal_gap_start >= 0:
                    if item.start_ms < legal_gap_start:
                        errors.append(f"同步与例外台账第 {row_number} 行：[{item.start_text}] 触发点早于所记首个合法空档开始")
                    if dialogue is not None:
                        overlapping_dialogue = [
                            spoken for spoken in dialogue if spoken.start_ms < visual_end and spoken.end_ms > visual_start
                        ]
                        if overlapping_dialogue:
                            dialogue_end = max(spoken.end_ms for spoken in overlapping_dialogue)
                            if legal_gap_start < dialogue_end:
                                errors.append(f"同步与例外台账第 {row_number} 行：合法空档开始早于相关对白结束")
                        intervening = [
                            spoken for spoken in dialogue if spoken.start_ms < item.start_ms and spoken.end_ms > legal_gap_start
                        ]
                        if intervening:
                            errors.append(
                                f"同步与例外台账第 {row_number} 行：合法空档开始与触发点之间存在新对白，非首个合法空档"
                            )

        elif item is not None and exc_type == "获批语音轻压对白":
            approved_voice_press.add(item.start_ms)
        elif item is not None and exc_type == "获批超长画面":
            approved_longs.add(item.start_ms)

        if values["复核结论"] != "通过":
            errors.append(f"同步与例外台账第 {row_number} 行：复核结论必须为“通过”")

    return len(rows), approved_voice_press, approved_longs, maximum_advance, maximum_delay, errors, warnings


def validate_sound_audit(
    path: Path, program_end: int, descriptions: list[Entry]
) -> tuple[int, list[str]]:
    errors: list[str] = []
    if not path.is_file():
        return 0, [f"找不到关键原声反查台账：{path}"]
    try:
        source = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return 0, ["关键原声反查台账必须使用 UTF-8 编码"]
    reader = csv.DictReader(io.StringIO(source, newline=""))
    if reader.fieldnames != SOUND_HEADERS:
        return 0, [f"关键原声反查台账表头必须严格为：{','.join(SOUND_HEADERS)}"]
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
            errors.append(f"关键原声反查台账第 {row_number} 行有空字段：{','.join(missing)}")

        sound_id = values["声音事件编号"]
        match = SND_ID_RE.fullmatch(sound_id)
        if not match:
            errors.append(f"关键原声反查台账第 {row_number} 行：编号必须使用 SND_0001 格式")
        elif int(match.group(1)) != index:
            errors.append(f"关键原声反查台账第 {row_number} 行：编号应为 SND_{index:04d}")
        if sound_id in seen:
            errors.append(f"关键原声反查台账第 {row_number} 行：编号 {sound_id} 重复")
        seen.add(sound_id)

        try:
            start_ms = timecode_to_ms(values["开始时间"])
        except ValueError as error:
            errors.append(f"关键原声反查台账第 {row_number} 行开始时间：{error}")
            start_ms = -1
        try:
            end_ms = timecode_to_ms(values["结束时间"])
        except ValueError as error:
            errors.append(f"关键原声反查台账第 {row_number} 行结束时间：{error}")
            end_ms = -1
        if start_ms >= 0 and end_ms >= 0:
            if end_ms <= start_ms:
                errors.append(f"关键原声反查台账第 {row_number} 行：结束必须晚于开始")
            if start_ms < previous_start:
                errors.append(f"关键原声反查台账第 {row_number} 行：事件未按开始时间升序排列")
            if end_ms > program_end:
                errors.append(f"关键原声反查台账第 {row_number} 行越过节目终点")
            previous_start = start_ms

        understandable = values["仅凭原声能否唯一理解"]
        if understandable not in {"是", "否", "部分"}:
            errors.append(f"关键原声反查台账第 {row_number} 行：仅凭原声能否唯一理解只能填写“是／否／部分”")
        disposition = values["处理结论"]
        if disposition not in {"口述已覆盖", "原声已足够"}:
            errors.append(f"关键原声反查台账第 {row_number} 行：处理结论只能填写“口述已覆盖／原声已足够”")

        coverage = values["成稿覆盖时间点"]
        required_fragments_text = values["必需文案片段"]
        if disposition == "原声已足够":
            if coverage != "原声已足够":
                errors.append(f"关键原声反查台账第 {row_number} 行：原声已足够时，成稿覆盖时间点须填“原声已足够”")
            if understandable != "是":
                errors.append(f"关键原声反查台账第 {row_number} 行：原声不能唯一理解时不得标记“原声已足够”")
            if values["需补足的视觉关系"] != "不适用" or required_fragments_text != "不适用":
                errors.append(f"关键原声反查台账第 {row_number} 行：原声已足够时，视觉关系和必需片段须填“不适用”")
        else:
            ref_texts = extract_timecode_refs(coverage)
            ref_starts: set[int] = set()
            if not ref_texts:
                errors.append(f"关键原声反查台账第 {row_number} 行：口述已覆盖时须列出覆盖口述的开始时间 HH:MM:SS.mmm")
            for rt in ref_texts:
                try:
                    ms = timecode_to_ms(rt)
                    if ms not in by_start:
                        errors.append(f"关键原声反查台账第 {row_number} 行引用的时间点不存在对应画面口述：{rt}")
                    else:
                        ref_starts.add(ms)
                except ValueError as error:
                    errors.append(f"关键原声反查台账第 {row_number} 行覆盖时间点 {rt}：{error}")

            if values["需补足的视觉关系"] == "不适用":
                errors.append(f"关键原声反查台账第 {row_number} 行：口述已覆盖时必须明确需补足的视觉关系")
            required_relations = [r.strip() for r in values["需补足的视觉关系"].split("|") if r.strip()]
            if len(required_relations) != len(set(required_relations)):
                errors.append(f"关键原声反查台账第 {row_number} 行：需补足的视觉关系不得重复")
            unknown_relations = set(required_relations) - SOUND_RELATIONS
            if unknown_relations:
                errors.append(f"关键原声反查台账第 {row_number} 行：未知视觉关系：{','.join(sorted(unknown_relations))}")
            mapping: dict[str, str] = {}
            if required_fragments_text == "不适用":
                errors.append(f"关键原声反查台账第 {row_number} 行：口述已覆盖时必须填写“关系=逐字片段”映射")
            else:
                for item_text in required_fragments_text.split("|"):
                    if "=" not in item_text:
                        errors.append(f"关键原声反查台账第 {row_number} 行：必需文案片段须使用“关系=逐字片段”格式")
                        continue
                    relation, fragment = (part.strip() for part in item_text.split("=", 1))
                    if not relation or not fragment:
                        errors.append(f"关键原声反查台账第 {row_number} 行：语义映射的关系和片段不能为空")
                        continue
                    if relation in mapping:
                        errors.append(f"关键原声反查台账第 {row_number} 行：语义映射关系 {relation} 重复")
                    mapping[relation] = fragment
            missing_rel = set(required_relations) - mapping.keys()
            extra_rel = mapping.keys() - set(required_relations)
            if missing_rel:
                errors.append(f"关键原声反查台账第 {row_number} 行缺少语义映射：{','.join(sorted(missing_rel))}")
            if extra_rel:
                errors.append(f"关键原声反查台账第 {row_number} 行映射了未声明的关系：{','.join(sorted(extra_rel))}")
            covered_text = "\n".join(by_start[ms].text for ms in sorted(ref_starts))
            for relation, fragment in mapping.items():
                if fragment not in covered_text:
                    errors.append(
                        f"关键原声反查台账第 {row_number} 行：所列覆盖条目正文未承载 {relation} 的片段“{fragment}”"
                    )
        if values["复核结论"] != "通过":
            errors.append(f"关键原声反查台账第 {row_number} 行：复核结论必须为“通过”")
    return len(rows), errors


def validate_reading_audit(
    path: Path,
    descriptions: list[Entry],
    dialogue: list[Subtitle] | None,
    approved_voice_press_starts: set[int],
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
            if speech.entry.start_ms in approved_voice_press_starts:
                continue
            for spoken in dialogue:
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
    stats = {"baseline": 0, "unchanged": 0, "changed_old": 0, "changed_new": 0, "change_rows": 0}
    try:
        baseline_entries = load_srt(baseline_path, "内容基线")
    except (OSError, UnicodeError, ValueError) as error:
        return stats, [str(error)]

    rem_dialogue = Counter(identity(item) for item in dialogue or [])
    baseline: list[Subtitle] = []
    for item in baseline_entries:
        key = identity(item)
        if rem_dialogue[key] > 0:
            rem_dialogue[key] -= 1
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

        if change_type == "删除":
            if values["新候选时间点"] != "不适用":
                errors.append(f"修订变更记录第 {row_number} 行：删除类型的新候选时间点须填“不适用”")
            if values["用户批准"] != "已批准":
                errors.append(f"修订变更记录第 {row_number} 行：删除旧基线条目必须获用户批准并填“已批准”")
        else:
            ref_texts = extract_timecode_refs(values["新候选时间点"])
            if not ref_texts:
                errors.append(f"修订变更记录第 {row_number} 行：{change_type}须列出至少一个新候选开始时间 HH:MM:SS.mmm")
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
                        if item.end_ms <= range_start or item.start_ms >= range_end:
                            errors.append(f"修订变更记录第 {row_number} 行：[{rt}] 不在所声明的变更区间内")

        if values["变更内容与画面证据"] == "不适用" or values["原稿未录或变更理由"] == "不适用":
            errors.append(f"修订变更记录第 {row_number} 行：必须填写变更内容与画面证据及理由")
        if values["用户批准"] not in {"不需要", "已批准"}:
            errors.append(f"修订变更记录第 {row_number} 行：用户批准只能填写“不需要”或“已批准”")
        if values["复核结论"] != "通过":
            errors.append(f"修订变更记录第 {row_number} 行：复核结论必须为“通过”")

    for old_item in changed_old:
        covered = any(
            old_item.start_ms < r_end and old_item.end_ms > r_start
            for r_start, r_end in old_covering_ranges
        )
        if not covered:
            scope_hint = "（patch 模式严禁改动声明区间之外的旧条）" if project_mode == "patch" else ""
            errors.append(
                f"旧基线条目 [{ms_to_timecode(old_item.start_ms)}--{ms_to_timecode(old_item.end_ms)}]"
                f"“{old_item.text[:24]}”发生变动或缺失，但未在修订变更记录中声明{scope_hint}"
            )

    for new_item in changed_new:
        count = referenced_new[new_item.start_ms]
        if count == 0:
            errors.append(f"新候选变动／新增条目 [{new_item.start_text}] 未在修订变更记录中登记证据")
        elif count > 1:
            errors.append(f"新候选变动／新增条目 [{new_item.start_text}] 在修订变更记录中被重复登记")

    return stats, errors


def validate_acceptance_record(
    path: Path, input_csv: Path, output_dir: Path
) -> tuple[int, list[str]]:
    errors: list[str] = []
    if not path.is_file():
        return 0, [f"找不到用户接受记录：{path}"]
    try:
        source = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return 0, ["用户接受记录必须使用 UTF-8 编码"]
    reader = csv.DictReader(io.StringIO(source, newline=""))
    if reader.fieldnames != ACCEPTANCE_HEADERS:
        return 0, [f"用户接受记录表头必须严格为：{','.join(ACCEPTANCE_HEADERS)}"]
    rows = list(reader)
    if not rows:
        return 0, ["用户接受记录没有任何接受条目"]

    candidate_hash = sha256(input_csv)
    resolved_output = output_dir.expanduser().resolve(strict=False)
    matched = 0
    for index, row in enumerate(rows, 1):
        row_number = index + 1
        values = {header: (row.get(header) or "").strip() for header in ACCEPTANCE_HEADERS}
        missing = [header for header, value in values.items() if not value]
        if missing:
            errors.append(f"用户接受记录第 {row_number} 行有空字段：{','.join(missing)}")
        record_id = values["接受记录编号"]
        match = ACCEPT_ID_RE.fullmatch(record_id)
        if not match:
            errors.append(f"用户接受记录第 {row_number} 行：编号必须使用 ACCEPT_0001 格式")
        elif int(match.group(1)) != index:
            errors.append(f"用户接受记录第 {row_number} 行：编号应为 ACCEPT_{index:04d}")
        try:
            recorded_output = Path(values["指定正式输出目录"]).expanduser().resolve(strict=False)
        except OSError as error:
            errors.append(f"用户接受记录第 {row_number} 行正式输出目录无效：{error}")
            continue
        if (
            values["候选工作表SHA256"].upper() == candidate_hash
            and str(recorded_output).casefold() == str(resolved_output).casefold()
            and values["接受状态"] == "已接受"
            and values["复核结论"] == "通过"
        ):
            matched += 1
    if matched != 1:
        errors.append(
            "权威晋升必须恰有一条用户接受记录同时匹配当前候选 SHA-256、已接受状态、指定正式输出目录与通过结论"
        )
    return len(rows), errors


def validate_output_policy(
    output_dir: Path, export_kind: str, allow_external_candidate_output: bool
) -> list[str]:
    errors: list[str] = []
    resolved = output_dir.expanduser().resolve(strict=False)
    parts = {part.casefold() for part in resolved.parts}
    formal_names = {"交付", "正式交付", "delivery", "deliverables"}
    draft_names = {"草稿", "draft", "drafts"}
    if export_kind == "candidate":
        if parts & formal_names:
            errors.append("候选导出不得写入交付／正式交付目录")
        if not parts & draft_names and not allow_external_candidate_output:
            errors.append(
                "候选导出默认须位于草稿目录；经用户明确授权写入外部路径时请加 --allow-external-candidate-output（身份仍为候选）"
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
    items: list[Subtitle] = [Subtitle(d.start_ms, d.end_ms, d.text) for d in descriptions]
    if export_dialogue is not None:
        items.extend(export_dialogue)
    elif include_dialogue and dialogue:
        items.extend(dialogue)
    items.sort(key=lambda s: (s.start_ms, s.end_ms))
    return items


def write_and_verify_outputs(
    track: list[Subtitle], output_dir: Path, basename: str, export_lrc: bool, digits: int
) -> tuple[Path, Path | None]:
    output_dir.mkdir(parents=True, exist_ok=True)
    srt_path = output_dir / f"{basename}.srt"
    with srt_path.open("w", newline="", encoding="utf-8-sig") as handle:
        for index, item in enumerate(track, 1):
            text = item.text.replace("\n", "\r\n")
            handle.write(
                f"{index}\r\n{ms_to_srt(item.start_ms)} --> {ms_to_srt(item.end_ms)}\r\n{text}\r\n\r\n"
            )
    if srt_path.read_bytes()[:3] != b"\xef\xbb\xbf":
        raise ValueError(f"导出 SRT 缺少 UTF-8 BOM：{srt_path}")
    exported_srt = load_srt(srt_path, "导出 SRT")
    if [identity(i) for i in exported_srt] != [identity(i) for i in track]:
        raise ValueError("导出后回读 SRT 与混轨结果不一致")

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
            lrc_lines.append(ts + item.text.replace("\n", "；"))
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
            if f"[{m.group(1)}:{m.group(2)}.{m.group(3)}]" != ms_to_lrc(item.start_ms, digits) or m.group(4) != item.text.replace("\n", "；"):
                raise ValueError(f"导出后 LRC 第 {idx} 行与混轨结果不一致")
    return srt_path, lrc_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_csv", nargs="?", type=Path, help="纯画面口述 CSV（使用 --project-dir 时可省略）")
    parser.add_argument("--project-dir", type=Path, help="项目目录；自动加载 草稿/项目配置.json")
    parser.add_argument("--config", type=Path, help="显式指定项目配置 JSON 路径")
    parser.add_argument("--output-dir", type=Path, help="导出目录")
    parser.add_argument("--export-basename", help="导出文件名前缀（默认按项目片名）")
    parser.add_argument("--program-end", help="节目硬终点 HH:MM:SS.mmm")
    parser.add_argument("--project-mode", choices=("new", "revision", "patch"))
    parser.add_argument("--dialogue-srt", type=Path, help="全片核准对白字幕 SRT（用于空档避让与防撞）")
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
    parser.add_argument("--max-sync-advance-ms", type=int)
    parser.add_argument("--long-cue-warning-ms", type=int)
    parser.add_argument("--long-cue-max-ms", type=int)
    parser.add_argument("--dialogue-guard-ms", type=int)
    parser.add_argument("--lrc-fraction-digits", type=int, choices=(2, 3), default=3)
    parser.add_argument("--export-kind", choices=("candidate", "authoritative"), default="candidate")
    parser.add_argument("--user-acceptance-record", type=Path)
    parser.add_argument("--allow-external-candidate-output", action="store_true")
    parser.add_argument(
        "--sync-to-source-dir",
        action="store_true",
        help="经用户授权后，每次导出同步复制为原片旁同名 SRT（覆盖前自动备份旧版到草稿/历史备份）",
    )
    args = parser.parse_args()

    config: dict = {}
    project_root: Path | None = None
    if args.config or args.project_dir:
        config_path = args.config if args.config else (args.project_dir / "草稿" / "项目配置.json")
        try:
            config = load_project_config(config_path)
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        project_root = (
            args.project_dir.expanduser().resolve(strict=False)
            if args.project_dir
            else config_path.expanduser().resolve(strict=False).parents[1]
        )

    def cfg_path(cli_val: Path | None, key: str) -> Path | None:
        if cli_val is not None:
            return cli_val
        if project_root is not None and config.get(key):
            return resolve_project_path(project_root, str(config[key]))
        return None

    input_csv = cfg_path(args.input_csv, "working_csv")
    output_dir = cfg_path(args.output_dir, "default_candidate_output_dir")
    if args.export_kind == "authoritative" and args.output_dir is None and project_root is not None:
        output_dir = project_root / "交付"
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
        else bool(config.get("export_lrc", True))
    )
    dialogue_srt = cfg_path(args.dialogue_srt, "dialogue_srt")
    export_dialogue_srt = cfg_path(args.export_dialogue_srt, "export_dialogue_srt")
    exception_audit = cfg_path(args.exception_audit, "exception_audit")
    sound_audit = cfg_path(args.sound_audit, "sound_audit")
    reading_audit = cfg_path(args.reading_audit, "reading_audit")
    baseline_srt = cfg_path(args.baseline_srt, "baseline_srt")
    revision_change_audit = cfg_path(args.revision_change_audit, "revision_change_audit")
    acceptance_record = cfg_path(args.user_acceptance_record, "user_acceptance_record")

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
        errors.append("开启了双轨混轨（include_dialogue），必须提供核准对白字幕 --dialogue-srt")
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

    if args.export_kind == "authoritative" and acceptance_record is None:
        errors.append("authoritative 导出必须提供 --user-acceptance-record")

    descriptions: list[Entry] = []
    if input_csv is not None:
        descriptions, load_errors = load_working_csv(input_csv)
        errors.extend(load_errors)

    dialogue: list[Subtitle] | None = None
    if dialogue_srt is not None:
        try:
            dialogue = load_srt(dialogue_srt, "核准对白字幕")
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

    avoid_dialogue = merge_dialogue_tracks(dialogue, export_dialogue)

    program_end: int | None = None
    if program_end_str:
        try:
            program_end = timecode_to_ms(str(program_end_str))
            if program_end <= 0:
                errors.append("节目终点必须晚于 00:00:00.000")
                program_end = None
        except ValueError as error:
            errors.append(f"节目终点：{error}")

    if program_end is not None:
        for item in descriptions:
            if item.end_ms > program_end:
                errors.append(f"第 {item.row} 行 [{item.start_text}] 越过节目终点 {program_end_str}")

    errors.extend(validate_pure_descriptions(descriptions, avoid_dialogue))
    errors.extend(validate_description_overlaps(descriptions))
    rate_errors, rate_metrics = validate_reading_rates(descriptions)
    errors.extend(rate_errors)

    exception_rows = 0
    approved_voice_press: set[int] = set()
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
        rev_stats, rev_errors = validate_revision_changes(
            revision_change_audit,
            baseline_srt,
            descriptions,
            avoid_dialogue,
            program_end,
            project_mode,
        )
        errors.extend(rev_errors)

    acceptance_rows = 0
    if (
        args.export_kind == "authoritative"
        and acceptance_record is not None
        and input_csv is not None
        and input_csv.is_file()
        and output_dir is not None
    ):
        acceptance_rows, acc_errors = validate_acceptance_record(
            acceptance_record, input_csv, output_dir
        )
        errors.extend(acc_errors)

    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        print(f"validation failed with {len(errors)} error(s)", file=sys.stderr)
        return 1

    assert output_dir is not None and program_end is not None
    export_track = build_export_track(descriptions, dialogue, include_dialogue, export_dialogue)
    try:
        srt_path, lrc_path = write_and_verify_outputs(
            export_track, output_dir, export_basename, export_lrc, args.lrc_fraction_digits
        )
    except (OSError, UnicodeError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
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
    print("SRT_DISPLAY_OVERLAP=0")
    print(f"APPROVED_VOICE_PRESS_DIALOGUE={len(approved_voice_press)}")
    print(f"APPROVED_LONG_CUES={len(approved_long_used)}")
    print(f"READING_DENSITY_MAX_OBSERVED={max((m.rate for m in rate_metrics), default=0.0):.3f}")
    print(f"EXCEPTION_AUDIT_ROWS={exception_rows}")
    print(f"SYNC_MAX_APPROVED_ADVANCE_MS={max_advance}")
    print(f"SYNC_MAX_APPROVED_DELAY_MS={max_delay}")
    print(f"SOUND_AUDIT_ROWS={sound_rows}")
    print(f"HARD_WINDOW_GAPS_GE_{long_gap_ms}MS={len(hard_gaps)}")
    for start, end in hard_gaps:
        print(f"HARD_WINDOW_GAP {ms_to_srt(start)} --> {ms_to_srt(end)} ({(end - start) / 1000:.3f}s)")
    if effective_gaps is None:
        print("MEASURED_READING_OCCUPANCY=NOT_PROVIDED")
        print("EFFECTIVE_UNUSED_GAPS=NOT_CALCULATED")
    else:
        print(f"MEASURED_READING_OCCUPANCY=COMPLETE ({reading_rows} rows)")
        print(f"EFFECTIVE_UNUSED_GAPS_GE_{long_gap_ms}MS={len(effective_gaps)}")
        for start, end in effective_gaps:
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
        print("AUTHORITY_STATUS=AUTHORITATIVE_USER_ACCEPTED")
        print(f"USER_ACCEPTANCE_RECORD_ROWS={acceptance_rows}")
    print(f"exported SRT={srt_path}")
    if lrc_path is not None:
        print(f"exported LRC={lrc_path}")

    should_sync_adjacent = args.sync_to_source_dir or (
        args.export_kind == "candidate" and bool(config.get("sync_candidate_to_source_dir", False))
    )
    if should_sync_adjacent:
        source_media_raw = config.get("source_media")
        if not source_media_raw:
            print("error: 项目配置缺少 source_media，无法同步到原片目录", file=sys.stderr)
            return 1
        adjacent_srt = Path(str(source_media_raw)).with_suffix(".srt")
        if adjacent_srt.is_file() and project_root is not None:
            backup_dir = project_root / "草稿" / "历史备份"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup_dest = backup_dir / f"{adjacent_srt.stem}.backup-{stamp}{adjacent_srt.suffix}"
            shutil.copy2(adjacent_srt, backup_dest)
            print(f"BACKUP_SAVED={backup_dest}")
        shutil.copy2(srt_path, adjacent_srt)
        print(f"SYNCED_ADJACENT_SRT={adjacent_srt}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
