#!/usr/bin/env python3
"""Shared schemas, dual-track helpers, timecode utilities, and parsers for create-audio-description."""

from __future__ import annotations

from bisect import bisect_left
import csv
import hashlib
import io
import json
import re
import shutil
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


SCRIPT_HEADERS = ["开始时间", "结束时间", "口述文案"]
LEGACY_SCRIPT_HEADERS = ["编号", "开始时间", "结束时间", "精确时长", "口述文案"]

EXCEPTION_HEADERS = [
    "例外编号",
    "口述开始时间",
    "例外类型",
    "真实画面开始",
    "真实画面结束",
    "合法空档开始",
    "偏移毫秒",
    "批准来源",
    "理由与画面证据",
    "复核结论",
]

SOUND_HEADERS = [
    "声音事件编号",
    "开始时间",
    "结束时间",
    "可听事件",
    "仅凭原声能否唯一理解",
    "连续画面证据",
    "需补足的视觉关系",
    "必需文案片段",
    "成稿覆盖时间点",
    "处理结论",
    "复核结论",
]

REVISION_CHANGE_HEADERS = [
    "变更编号",
    "变更类型",
    "区间开始",
    "区间结束",
    "旧基线时间范围",
    "新候选时间点",
    "变更内容与画面证据",
    "原稿未录或变更理由",
    "用户批准",
    "复核结论",
]

READING_HEADERS = [
    "试读编号",
    "口述开始时间",
    "实测方式",
    "实测开始时间",
    "实测完成时间",
    "备注",
    "复核结论",
]

TIMECODE_RE = re.compile(r"^(\d{2,}):(\d{2}):(\d{2})\.(\d{3})$")
TIMECODE_FIND_RE = re.compile(r"\d{2,}:\d{2}:\d{2}\.\d{3}")
SRT_RANGE_RE = re.compile(
    r"^(\d{2,}):(\d{2}):(\d{2})[,.](\d{3})\s+-->\s+"
    r"(\d{2,}):(\d{2}):(\d{2})[,.](\d{3})$"
)
ID_RE = re.compile(r"^AD_(\d{4,})$")
EXC_ID_RE = re.compile(r"^EXC_(\d{4,})$")
SND_ID_RE = re.compile(r"^SND_(\d{4,})$")
CHG_ID_RE = re.compile(r"^CHG_(\d{4,})$")
READ_ID_RE = re.compile(r"^READ_(\d{4,})$")
LRC_LINE_RE = re.compile(r"^\[(\d+):(\d{2})\.(\d{2,3})\](.*)$")
FORBIDDEN_LABEL_RE = re.compile(
    r"^\s*(?:(?:口述|描述|字幕|旁白|画面|音效|歌声|对白)\s*[:：]|"
    r"\[(?:口述|描述|字幕|旁白|画面|音效|歌声|对白)\]|"
    r"【(?:口述|描述|字幕|旁白|画面|音效|歌声|对白)】)"
)
STYLE_TAG_RE = re.compile(r"\{\\[^}]*\}|</?[a-zA-Z][^>]*>")

VALID_END_PUNCTUATION = set("。！？!?…\"'”’」』）)》】—.")

# 条目类型标记（HZYH CueRole whitespace v1，与“话中有画”共用）：0 为空格、1 为制表符，前后各两个制表符，共 52 个字符。
# SRT 放在时间码行末尾，LRC 放在时间戳之后。
ROLE_DESCRIPTION = "description"
ROLE_SUBTITLE = "subtitle"
ROLE_MARKERS = {
    role: "\t\t" + "".join(f"{byte:08b}" for byte in b"HZYH" + bytes((1, code))).translate({48: " ", 49: "\t"}) + "\t\t"
    for role, code in ((ROLE_DESCRIPTION, 1), (ROLE_SUBTITLE, 2))
}
ROLE_MARKER_LENGTH = 52

SOUND_RELATIONS = {
    "主体",
    "原因",
    "对象",
    "即时结果",
    "最终状态或去向",
    "反应",
    "空间位置",
    "支撑面",
    "行动肢体或工具",
    "接触部位",
    "动作与受力方向",
    "画面文字",
}

EXCEPTION_TYPES = {"获批提前", "获批延后补述", "获批语音轻压对白", "获批超长画面"}
REVISION_CHANGE_TYPES = {"改写", "拆分", "合并", "新增", "删除"}
MEASURED_READING_METHODS = {"人工秒表实测", "指定配音者实测", "项目TTS实测"}

# 只记片型名称，写法在 references/genre-guidelines.md，不在这里另写一份
GENRES = {"drama": "剧情片／剧集", "animation": "动画／喜剧", "documentary": "纪录片／科教"}

DEFAULT_READING_BUFFER_MS = 200
DEFAULT_LONG_GAP_MS = 3000
DEFAULT_LONG_CUE_WARNING_MS = 8000
DEFAULT_LONG_CUE_MAX_MS = 12000
DEFAULT_MAX_SYNC_ADVANCE_MS = 500
DEFAULT_DIALOGUE_GUARD_MS = 150
DEFAULT_SHORT_WINDOW_MS = 1200
DEFAULT_SHORT_DIALOGUE_MS = 800
DEFAULT_LINT_REF_CPS = 7.0
DEFAULT_LONG_UNITS = 28
DEFAULT_MAX_CLAUSES = 3

CLAUSE_SPLIT_RE = re.compile(r"[，,；;。！？!?]+")
MAJOR_PAUSE_CHARS = set("，,；;。！？!?：:")
MINOR_PAUSE_CHARS = set("、")
TRAILING_PUNCT_CHARS = "。！？!?…\"'”’」』）)》】—. "


@dataclass(frozen=True)
class Entry:
    row: int
    clip_id: str
    start_text: str
    end_text: str
    start_ms: int
    end_ms: int
    duration_ms: int
    text: str


@dataclass(frozen=True)
class Subtitle:
    start_ms: int
    end_ms: int
    text: str
    role: str | None = field(default=None, compare=False)   # 没有标记时为 None


def role_of(marker: str) -> str | None:
    """完整匹配 52 个字符才算标记；普通空白、残缺或未知版本都不算。"""
    return next((role for role, value in ROLE_MARKERS.items() if value == marker), None)


def was_watched(mode: str) -> bool:
    """笔记里的画面核查方式是否算看过。后面可以加说明，如“抽帧核查＋局部放大”；写明没做完的不算。"""
    return mode.startswith(("连续观看", "抽帧核查")) and not re.search("未完成|未核|待", mode)


def notes_section(body: str, title: str) -> str:
    """笔记里某一节的正文。只认标题，不认序号：以前的模板多一节，覆盖表的序号不同。"""
    head = re.search(rf"^## \d+\. {re.escape(title)}.*$", body, re.M)
    return re.split(r"^## ", body[head.end():], maxsplit=1, flags=re.M)[0] if head else ""


def timecode_to_ms(value: str) -> int:
    match = TIMECODE_RE.fullmatch(value.strip())
    if not match:
        raise ValueError("时间码必须使用 HH:MM:SS.mmm")
    hours, minutes, seconds, milliseconds = map(int, match.groups())
    if minutes >= 60 or seconds >= 60:
        raise ValueError("分钟和秒必须小于 60")
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + milliseconds


def valid_timecode(value: str) -> bool:
    try:
        timecode_to_ms(value)
        return True
    except ValueError:
        return False


def ms_to_timecode(value: int) -> str:
    if value < 0:
        raise ValueError("毫秒数不能为负")
    hours, remainder = divmod(value, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{milliseconds:03d}"


def ms_to_srt(value: int) -> str:
    return ms_to_timecode(value).replace(".", ",")


def ms_to_lrc(value: int, digits: int = 3) -> str:
    if digits == 2:
        units = value // 10
        total_seconds, fraction = divmod(units, 100)
    else:
        total_seconds, fraction = divmod(value, 1000)
    minutes, seconds = divmod(total_seconds, 60)
    return f"[{minutes:02d}:{seconds:02d}.{fraction:0{digits}d}]"


def extract_timecode_refs(text: str) -> list[str]:
    return TIMECODE_FIND_RE.findall(text)


def identity(item: Entry | Subtitle) -> tuple[int, int, str]:
    return (item.start_ms, item.end_ms, item.text)


def reading_units(text: str) -> int:
    """Count conservative spoken units: strip SRT/ASS style tags, count every Unicode letter or digit once."""
    cleaned = STYLE_TAG_RE.sub("", text)
    return sum(1 for char in cleaned if char.isalnum())


def count_clauses(text: str) -> int:
    """Count spoken clauses separated by major punctuation (excluding enumeration commas)."""
    cleaned = STYLE_TAG_RE.sub("", text).strip()
    if not cleaned:
        return 0
    parts = [part for part in CLAUSE_SPLIT_RE.split(cleaned) if any(ch.isalnum() for ch in part)]
    return len(parts)


def estimate_spoken_ms(text: str, ref_cps: float = DEFAULT_LINT_REF_CPS) -> int:
    """Softly estimate spoken duration in ms, accounting for internal punctuation pauses."""
    if ref_cps <= 0:
        raise ValueError("参考语速 ref_cps 必须大于 0")
    cleaned = STYLE_TAG_RE.sub("", text).strip()
    units = sum(1 for char in cleaned if char.isalnum())
    if units == 0:
        return 0
    body = cleaned.rstrip(TRAILING_PUNCT_CHARS)
    pause_ms = sum(
        150 if ch in MAJOR_PAUSE_CHARS else (80 if ch in MINOR_PAUSE_CHARS else 0)
        for ch in body
    )
    return int(round((units / ref_cps) * 1000)) + pause_ms


OVERRUN_TOLERANCE_MS = 500


@dataclass(frozen=True)
class TimingRisk:
    cue: Entry | Subtitle
    estimate_ms: int
    display_ms: int
    intrusion_ms: int
    boundary: str

    @property
    def level(self) -> str:
        if self.intrusion_ms > OVERRUN_TOLERANCE_MS:
            return "高风险"
        return "需复核" if self.intrusion_ms else "仅超显示窗"


def timing_risks(track: list[Entry] | list[Subtitle], dialogue: list[Subtitle] | None,
                 program_end: int | None, ref_cps: float) -> list[TimingRisk]:
    """Separate display overflow from a collision with the next protected event."""
    starts = sorted(d.start_ms for d in dialogue or [])
    risks = []
    for index, cue in enumerate(track):
        estimate = estimate_spoken_ms(cue.text, ref_cps)
        finish = cue.start_ms + estimate
        if finish <= cue.end_ms:
            continue
        boundaries = []
        if index+1 < len(track):
            boundaries.append((track[index+1].start_ms, "下条字幕"))
        j = bisect_left(starts, cue.end_ms)
        if j < len(starts):
            boundaries.append((starts[j], "下句对白"))
        if program_end is not None:
            boundaries.append((program_end, "节目终点"))
        when, label = min(boundaries, default=(finish, "后续边界未知"))
        risks.append(TimingRisk(cue, estimate, finish - cue.end_ms, max(0, finish - when), label))
    return sorted(risks, key=lambda item: (-item.intrusion_ms, -item.display_ms))


def risk_summary(risks: list[TimingRisk]) -> str:
    return " ".join(f"{level}={sum(r.level == level for r in risks)}"
                    for level in ("仅超显示窗", "需复核", "高风险"))


@contextmanager
def work_dir(parent: Path):
    """Yield a private staging folder inside parent and remove it afterwards.

    tempfile asks for mode 0o700. On Windows, recent Python versions turn that into an
    owner-only ACL, which locks out sandboxed callers (WinError 5). Inherit the parent's ACL.
    """
    path = Path(parent) / f"tmp{uuid.uuid4().hex[:12]}"
    path.mkdir()
    try:
        yield str(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest().upper()


def write_csv_rows(path: Path, headers: list[str], rows: list[list[Any]] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle, lineterminator="\r\n")
        writer.writerow(headers)
        if rows:
            writer.writerows(rows)


def split_joined_cues(lines: list[str]) -> list[list[str]]:
    """一块里有几个时间码行的，是条目之间少了空行，分成几条，规则与桌面版读字幕的相同。
    紧挨在下一个时间码行前面的单独一行数字是那一条的序号；没有序号的补一个。"""
    rows = [i for i, line in enumerate(lines) if SRT_RANGE_RE.fullmatch(line.strip())]
    if len(rows) < 2 or rows[0] != 1:
        return [lines]
    starts = [0]
    for row in rows[1:]:
        starts.append(row - 1 if lines[row - 1].strip().isdigit() else row)
    blocks = ["\n".join(lines[a:b]).rstrip().split("\n") for a, b in zip(starts, starts[1:] + [len(lines)])]
    return [block if block[0].strip().isdigit() else ["0", *block] for block in blocks]


def load_srt(path: Path, label: str = "原字幕", allow_empty: bool = False) -> list[Subtitle]:
    if not path.is_file():
        raise ValueError(f"找不到{label}：{path}")
    raw = path.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        if allow_empty:
            return []
        raise ValueError(f"{label}为空：{path}")
    result: list[Subtitle] = []
    blocks = [cue for block in re.split(r"\n{2,}", raw) for cue in split_joined_cues(block.splitlines())]
    for block_number, lines in enumerate(blocks, 1):
        if len(lines) < 3 or not lines[0].strip().isdigit():
            raise ValueError(f"{label}第 {block_number} 块格式错误")
        match = SRT_RANGE_RE.fullmatch(lines[1].strip())
        if not match:
            raise ValueError(f"{label}第 {block_number} 块时间轴错误")
        values = match.groups()
        start_ms = ((int(values[0]) * 60 + int(values[1])) * 60 + int(values[2])) * 1000 + int(values[3])
        end_ms = ((int(values[4]) * 60 + int(values[5])) * 60 + int(values[6])) * 1000 + int(values[7])
        if any(int(values[i]) >= 60 for i in (1, 2, 5, 6)):
            raise ValueError(f"{label}第 {block_number} 块分秒越界")
        if not "\n".join(lines[2:]).strip():
            raise ValueError(f"{label}第 {block_number} 块正文为空")
        if end_ms <= start_ms:
            raise ValueError(f"{label}第 {block_number} 块持续时间无效")
        role = role_of(lines[1][-ROLE_MARKER_LENGTH:])
        result.append(Subtitle(start_ms, end_ms, "\n".join(lines[2:]), role))
    return result


def write_srt(path: Path, items: list[Subtitle]) -> None:
    blocks = []
    for idx, sub in enumerate(items, 1):
        start_tc = ms_to_timecode(sub.start_ms).replace(".", ",")
        end_tc = ms_to_timecode(sub.end_ms).replace(".", ",")
        blocks.append(f"{idx}\n{start_tc} --> {end_tc}\n{sub.text}")
    path.write_text("\n\n".join(blocks) + ("\n" if blocks else ""), encoding="utf-8-sig", newline="\r\n")


def load_working_csv(path: Path) -> tuple[list[Entry], list[str]]:
    """Load 3-column pure-description CSV (auto-generates ID/duration) or legacy 5-column CSV."""
    if not path.is_file():
        return [], [f"找不到输入文件：{path}"]
    entries: list[Entry] = []
    errors: list[str] = []
    try:
        source = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return [], ["输入 CSV 必须使用 UTF-8 编码"]
    reader = csv.DictReader(io.StringIO(source, newline=""))
    is_legacy = reader.fieldnames == LEGACY_SCRIPT_HEADERS
    if reader.fieldnames != SCRIPT_HEADERS and not is_legacy:
        return [], [
            f"表头须为：{','.join(SCRIPT_HEADERS)}（亦兼容旧五列格式：{','.join(LEGACY_SCRIPT_HEADERS)}）"
        ]

    for index, row in enumerate(reader, 1):
        row_number = index + 1
        if None in row:   # 多出来的列会被读取程序丢掉，文字就少了一截
            errors.append(f"第 {row_number} 行多了一列，多出的是“{','.join(row[None])[:40]}”。"
                          "文案里有半角逗号时改成全角，或给整格文案加上双引号")
        start_text = (row["开始时间"] or "").strip()
        end_text = (row["结束时间"] or "").strip()
        spoken_text = (row["口述文案"] or "").replace("\r\n", "\n").replace("\r", "\n")

        try:
            start_ms = timecode_to_ms(start_text)
        except ValueError as error:
            errors.append(f"第 {row_number} 行开始时间：{error}")
            start_ms = -1
        try:
            end_ms = timecode_to_ms(end_text)
        except ValueError as error:
            errors.append(f"第 {row_number} 行结束时间：{error}")
            end_ms = -1

        if is_legacy:
            clip_id = (row["编号"] or "").strip()
            if not ID_RE.fullmatch(clip_id):
                errors.append(f"第 {row_number} 行：编号必须使用 AD_0001 格式")
            duration_text = (row["精确时长"] or "").strip()
            try:
                duration_ms = int(duration_text)
                if duration_ms <= 0:
                    raise ValueError
            except ValueError:
                errors.append(f"第 {row_number} 行：精确时长必须为正整数毫秒")
                duration_ms = -1
            if start_ms >= 0 and end_ms >= 0 and end_ms > start_ms and duration_ms >= 0:
                if end_ms - start_ms != duration_ms:
                    errors.append(f"第 {row_number} 行：精确时长应为 {end_ms - start_ms}，当前为 {duration_ms}")
        else:
            clip_id = f"AD_{index:04d}"
            duration_ms = (end_ms - start_ms) if (start_ms >= 0 and end_ms > start_ms) else -1

        if not spoken_text.strip():
            errors.append(f"第 {row_number} 行：口述文案不能为空")
        if start_ms >= 0 and end_ms >= 0 and end_ms <= start_ms:
            errors.append(f"第 {row_number} 行：结束时间必须晚于开始时间")

        entries.append(
            Entry(row_number, clip_id, start_text, end_text, start_ms, end_ms, duration_ms, spoken_text)
        )

    if not entries:
        errors.append("输入 CSV 没有任何条目")

    seen_starts: set[int] = set()
    previous: Entry | None = None
    for entry in entries:
        if entry.start_ms >= 0:
            if entry.start_ms in seen_starts:
                errors.append(f"第 {entry.row} 行：开始时间 {entry.start_text} 重复（两条口述不能同一毫秒开始）")
            seen_starts.add(entry.start_ms)
        if previous and entry.start_ms >= 0 and previous.start_ms >= 0:
            if entry.start_ms < previous.start_ms:
                errors.append(f"第 {entry.row} 行：条目未按开始时间升序排列")
        previous = entry
    return entries, errors


def load_project_config(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        raise ValueError(f"找不到项目配置文件：{config_path}")
    try:
        data = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as error:
        raise ValueError(f"项目配置 JSON 无效：{error}") from error
    if not isinstance(data, dict):
        raise ValueError("项目配置 JSON 顶层必须是对象")
    return data


CONFIG_NAME = "项目配置.json"


class Layout:
    """工程里各样东西放在哪里。现在的工程平铺在一个文件夹里；以前的放在“草稿”和“交付”里，名字也不同，照原来的位置读写。"""

    def __init__(self, project_dir: Path) -> None:
        self.root = root = Path(project_dir)
        self.old = (root / "草稿").is_dir() and not (root / CONFIG_NAME).is_file()
        base = root / "草稿" if self.old else root
        self.config = base / CONFIG_NAME
        self.notes = base / ("看片笔记与人物表.md" if self.old else "分析笔记.md")
        self.evidence = base / "临时证据" if self.old else root / "画面截图"
        self.reviews = self.evidence / "画面反查" if self.old else self.evidence
        self.lint_report = self.evidence / "体检明细.md" if self.old else root / "检查报告.md"
        self.backups = base / "历史备份"
        self.adjacent_state = base / "同名字幕.sha256"
        self.delivery = root / "交付" if self.old else root


def config_root(config_path: Path) -> Path:
    """项目配置属于哪个工程。"""
    folder = config_path.expanduser().resolve(strict=False).parent
    return folder.parent if folder.name == "草稿" else folder


def resolve_project_path(project_dir: Path, raw: str | None) -> Path | None:
    if not raw:
        return None
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate
    return (project_dir / candidate).resolve(strict=False)


def merge_dialogue_tracks(*tracks: list[Subtitle] | None) -> list[Subtitle] | None:
    """Merge one or more dialogue tracks for avoidance/linting, deduplicating identical cues."""
    merged: list[Subtitle] = []
    seen: set[tuple[int, int, str]] = set()
    any_present = False
    for track in tracks:
        if track is None:
            continue
        any_present = True
        for item in track:
            key = identity(item)
            if key not in seen:
                seen.add(key)
                merged.append(item)
    if not any_present:
        return None
    merged.sort(key=lambda s: (s.start_ms, s.end_ms))
    return merged
