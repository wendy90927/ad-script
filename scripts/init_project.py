#!/usr/bin/env python3
"""Initialize an isolated dual-track audio-description project (new, revision, or patch mode)."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    ACCEPTANCE_HEADERS,
    DEFAULT_DIALOGUE_GUARD_MS,
    DEFAULT_LONG_CUE_MAX_MS,
    DEFAULT_LONG_CUE_WARNING_MS,
    DEFAULT_LONG_GAP_MS,
    DEFAULT_MAX_SYNC_ADVANCE_MS,
    DEFAULT_READING_BUFFER_MS,
    EXCEPTION_HEADERS,
    GENRE_PRESETS,
    READING_HEADERS,
    REVISION_CHANGE_HEADERS,
    SCRIPT_HEADERS,
    SOUND_HEADERS,
    identity,
    load_srt,
    ms_to_timecode,
    sha256,
    valid_timecode,
    write_csv_rows,
)

INVALID_TITLE_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
ASSETS_DIR = Path(__file__).resolve().parents[1] / "assets"
ENGINEERING_ROOT_NAME = "口述影像工程"
SUBTITLE_AD_RE = re.compile(
    r"(?i)(?:tryray\.app|getray\.app|opensubtitles\.org|"
    r"点击播放[,，\s]*字幕即现|厌倦了搜索字幕|即刻生成字幕|免费下载字幕)"
)


def is_subtitle_ad(text: str) -> bool:
    return bool(SUBTITLE_AD_RE.search(text))


def write_cleaned_srt(path: Path, items: list) -> None:
    blocks = []
    for idx, sub in enumerate(items, 1):
        start_tc = ms_to_timecode(sub.start_ms).replace(".", ",")
        end_tc = ms_to_timecode(sub.end_ms).replace(".", ",")
        blocks.append(f"{idx}\n{start_tc} --> {end_tc}\n{sub.text}")
    path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8-sig", newline="\r\n")


def normalized_title(value: str) -> str:
    title = value.strip()
    if (
        not title
        or title in {".", ".."}
        or title.endswith((" ", "."))
        or INVALID_TITLE_RE.search(title)
    ):
        raise ValueError("片名为空或包含 Windows 文件名禁用字符")
    return title


def normalized_note(value: str | None, default: str, label: str) -> str:
    if value is None:
        return default
    note = value.strip()
    if not note or "\n" in note or "\r" in note:
        raise ValueError(f"{label}必须是非空单行文本")
    return note


def resolve_file(value: Path, label: str) -> Path:
    try:
        resolved = value.expanduser().resolve(strict=True)
    except OSError as error:
        raise ValueError(f"找不到{label}：{value}（{error}）") from error
    if not resolved.is_file():
        raise ValueError(f"{label}不是文件：{resolved}")
    return resolved


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_media", type=Path, help="原片路径（始终只读）")
    parser.add_argument(
        "--workspace-root",
        type=Path,
        default=None,
        help="项目创建所在目录（省略时默认建在 <原片目录>/<片名或简写>口述影像工程/<集数或文件名>/）",
    )
    parser.add_argument(
        "--engineering-dir",
        help="原片目录内收拢工程的文件夹名（如 示例剧集口述影像工程；省略时默认取 <原片父目录名>口述影像工程）",
    )
    parser.add_argument("--title", help="正式片名或集数；省略时采用原片文件名去扩展名（如 01、02）")
    parser.add_argument(
        "--no-clean-subtitle-ads",
        action="store_true",
        help="导入外挂对白字幕时不自动清理常见下载站广告条目（默认自动清理，原始字幕始终只读不动）",
    )
    sync_group = parser.add_mutually_exclusive_group()
    sync_group.add_argument(
        "--sync-to-source-dir",
        dest="sync_to_source_dir",
        action="store_true",
        default=None,
        help="每次导出草稿与正式版均自动同步为原片旁同名 SRT，并把原片旁原有同名字幕收进项目 原始字幕/ 目录（当项目建在原片目录时默认开启）",
    )
    sync_group.add_argument(
        "--no-sync-to-source-dir",
        dest="sync_to_source_dir",
        action="store_false",
        help="关闭自动同步到原片旁同名 SRT，且不移动原片旁原有同名字幕",
    )
    parser.add_argument("--program-end", help="节目硬终点，格式 HH:MM:SS.mmm")
    parser.add_argument(
        "--project-mode",
        choices=("new", "revision", "patch"),
        default="new",
        help="项目模式：new 全片新制 / revision 全片修订 / patch 局部定点精修",
    )
    parser.add_argument(
        "--genre",
        choices=tuple(GENRE_PRESETS.keys()),
        default="drama",
        help="片型风格预设：drama 剧情剧集 / animation 动画喜剧 / documentary 纪录片科教",
    )
    parser.add_argument(
        "--source-language",
        choices=("zh", "non-zh", "mixed"),
        default="zh",
        help="原片对白语言：zh 中文（不并入对白）；non-zh 外语（并入全量对白）；mixed 中外混语（中文仅避让不导字幕，仅并入外文对白字幕）",
    )
    parser.add_argument("--dialogue-srt", type=Path, help="全片原对白字幕（用于空档避让；将复制固化为草稿/基线/核准对白字幕.srt）")
    parser.add_argument(
        "--foreign-dialogue-srt",
        type=Path,
        help="中外混语片专用：仅含外文对白译文的字幕（固化为草稿/基线/外文对白字幕.srt，导出时仅混入此轨）",
    )
    include_group = parser.add_mutually_exclusive_group()
    include_group.add_argument("--include-dialogue", dest="include_dialogue", action="store_true", default=None)
    include_group.add_argument("--no-include-dialogue", dest="include_dialogue", action="store_false")
    parser.add_argument("--no-lrc", action="store_true", help="只导出 SRT，不生成 LRC")
    parser.add_argument(
        "--baseline-srt",
        type=Path,
        help="revision 或 patch 模式必需：已有只读基线 SRT（自动固化到草稿/基线/内容基线.srt）",
    )
    parser.add_argument(
        "--empty-working-csv",
        action="store_true",
        help="revision/patch 模式下不自动由基线 SRT 预填纯口述工作表",
    )
    parser.add_argument(
        "--with-reading-audit",
        action="store_true",
        help="同时创建草稿/实测朗读记录.csv（仅当计划记录真实计时朗读时开启）",
    )
    parser.add_argument("--target-audience", help="目标受众与分级（单行文本）")
    parser.add_argument("--platform-spec", help="委托方、平台或地区规范（单行文本）")
    parser.add_argument("--reading-buffer-ms", type=int, default=DEFAULT_READING_BUFFER_MS)
    parser.add_argument("--long-gap-ms", type=int, default=DEFAULT_LONG_GAP_MS)
    parser.add_argument("--max-sync-advance-ms", type=int, default=DEFAULT_MAX_SYNC_ADVANCE_MS)
    parser.add_argument("--long-cue-warning-ms", type=int, default=DEFAULT_LONG_CUE_WARNING_MS)
    parser.add_argument("--long-cue-max-ms", type=int, default=DEFAULT_LONG_CUE_MAX_MS)
    parser.add_argument("--dialogue-guard-ms", type=int, default=DEFAULT_DIALOGUE_GUARD_MS)
    args = parser.parse_args()

    try:
        source_media = resolve_file(args.source_media, "原片")
        workspace_root = (
            args.workspace_root.expanduser().resolve(strict=True)
            if args.workspace_root is not None
            else source_media.parent.resolve(strict=True)
        )
        if not workspace_root.is_dir():
            raise ValueError(f"工作根目录不是目录：{workspace_root}")
        dialogue_srt = resolve_file(args.dialogue_srt, "对白字幕") if args.dialogue_srt else None
        foreign_dialogue_srt = (
            resolve_file(args.foreign_dialogue_srt, "外文对白字幕") if args.foreign_dialogue_srt else None
        )
        baseline_srt = resolve_file(args.baseline_srt, "基线 SRT") if args.baseline_srt else None
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    sync_to_source_dir = (
        args.sync_to_source_dir
        if args.sync_to_source_dir is not None
        else (workspace_root == source_media.parent.resolve(strict=True))
    )
    adjacent_srt = source_media.with_suffix(".srt")
    has_adjacent_srt = adjacent_srt.is_file()
    if dialogue_srt is None and sync_to_source_dir and has_adjacent_srt:
        dialogue_srt = adjacent_srt

    include_dialogue = (
        args.include_dialogue
        if args.include_dialogue is not None
        else (args.source_language == "non-zh")
    )
    use_foreign_export_track = args.source_language == "mixed" or foreign_dialogue_srt is not None
    if use_foreign_export_track and include_dialogue:
        print(
            "error: 中外混语模式或提供 --foreign-dialogue-srt 时不能同时开启全量对白混轨（--include-dialogue）",
            file=sys.stderr,
        )
        return 1

    if args.program_end and not valid_timecode(args.program_end):
        print("error: --program-end 必须使用 HH:MM:SS.mmm，且分钟和秒小于 60", file=sys.stderr)
        return 1
    if args.reading_buffer_ms < 0 or args.dialogue_guard_ms < 0:
        print("error: --reading-buffer-ms 与 --dialogue-guard-ms 不能为负数", file=sys.stderr)
        return 1
    for label, value in {
        "--long-gap-ms": args.long_gap_ms,
        "--max-sync-advance-ms": args.max_sync_advance_ms,
        "--long-cue-warning-ms": args.long_cue_warning_ms,
        "--long-cue-max-ms": args.long_cue_max_ms,
    }.items():
        if value <= 0:
            print(f"error: {label} 必须大于 0", file=sys.stderr)
            return 1
    if args.long_cue_warning_ms >= args.long_cue_max_ms:
        print("error: --long-cue-warning-ms 必须小于 --long-cue-max-ms", file=sys.stderr)
        return 1

    if args.project_mode in {"revision", "patch"}:
        if baseline_srt is None:
            print(f"error: {args.project_mode} 模式必须提供 --baseline-srt", file=sys.stderr)
            return 1
    elif baseline_srt is not None:
        print("error: --baseline-srt 只能与 revision 或 patch 模式一起使用", file=sys.stderr)
        return 1

    dialogue_items = []
    if dialogue_srt is not None:
        try:
            dialogue_items = load_srt(dialogue_srt, "对白字幕")
        except (OSError, UnicodeError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 1

    foreign_dialogue_items = []
    if foreign_dialogue_srt is not None:
        try:
            foreign_dialogue_items = load_srt(foreign_dialogue_srt, "外文对白字幕", allow_empty=True)
        except (OSError, UnicodeError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 1

    baseline_items = []
    if baseline_srt is not None:
        try:
            baseline_items = load_srt(baseline_srt, "基线 SRT")
        except (OSError, UnicodeError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 1

    try:
        title = normalized_title(args.title if args.title is not None else source_media.stem)
        target_audience = normalized_note(args.target_audience, "按原节目受众与分级核准", "目标受众与分级")
        platform_spec = normalized_note(args.platform_spec, "未提供；采用国际共同基线与本 SKILL 默认约定", "平台规范")
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    source_dir = source_media.parent.resolve(strict=True)
    if workspace_root == source_dir:
        if args.engineering_dir:
            try:
                eng_name = normalized_title(args.engineering_dir)
            except ValueError as error:
                print(f"error: 工程目录名无效：{error}", file=sys.stderr)
                return 1
        else:
            parent_label = source_dir.name.strip()
            eng_name = f"{parent_label}{ENGINEERING_ROOT_NAME}" if parent_label else ENGINEERING_ROOT_NAME
        project_dir = workspace_root / eng_name / title
    else:
        project_dir = workspace_root / f"{title}-口述影像"
    if project_dir.exists():
        print(f"error: 项目目录已存在，不会覆盖：{project_dir}", file=sys.stderr)
        return 1

    draft_dir = project_dir / "草稿"
    baseline_dir = draft_dir / "基线"
    delivery_dir = project_dir / "交付"
    working_csv = draft_dir / f"{title}_画面口述.csv"
    exception_csv = draft_dir / "同步与例外台账.csv"
    sound_csv = draft_dir / "关键原声反查台账.csv"
    acceptance_csv = draft_dir / "用户接受记录.csv"
    reading_csv = draft_dir / "实测朗读记录.csv"
    revision_csv = draft_dir / "修订变更记录.csv"
    notes_md = draft_dir / "看片笔记与人物表.md"
    config_json = draft_dir / "项目配置.json"
    state_md = draft_dir / "项目状态.md"
    project_baseline = baseline_dir / "内容基线.srt"
    project_dialogue = baseline_dir / "核准对白字幕.srt"
    project_foreign_dialogue = baseline_dir / "外文对白字幕.srt"

    try:
        draft_dir.mkdir(parents=True, exist_ok=False)
        delivery_dir.mkdir()

        # 双轨分离：预填纯画面口述（从基线中自动剔除对白字幕与外文对白字幕）
        initial_rows = []
        if baseline_items and not args.empty_working_csv:
            rem_dialogue = Counter(identity(d) for d in dialogue_items)
            for d in foreign_dialogue_items:
                key = identity(d)
                if rem_dialogue[key] == 0:
                    rem_dialogue[key] = 1
            for sub in baseline_items:
                key = identity(sub)
                if rem_dialogue[key] > 0:
                    rem_dialogue[key] -= 1
                    continue
                initial_rows.append([ms_to_timecode(sub.start_ms), ms_to_timecode(sub.end_ms), sub.text])

        write_csv_rows(working_csv, SCRIPT_HEADERS, initial_rows)
        write_csv_rows(exception_csv, EXCEPTION_HEADERS)
        write_csv_rows(sound_csv, SOUND_HEADERS)
        write_csv_rows(acceptance_csv, ACCEPTANCE_HEADERS)

        if args.with_reading_audit:
            write_csv_rows(reading_csv, READING_HEADERS)

        dialogue_rel = None
        cleaned_ad_count = 0
        if dialogue_srt is not None:
            baseline_dir.mkdir(parents=True, exist_ok=True)
            if not args.no_clean_subtitle_ads:
                kept_dialogue = [sub for sub in dialogue_items if not is_subtitle_ad(sub.text)]
                cleaned_ad_count = len(dialogue_items) - len(kept_dialogue)
                if cleaned_ad_count > 0:
                    dialogue_items = kept_dialogue
                    write_cleaned_srt(project_dialogue, dialogue_items)
                else:
                    shutil.copy2(dialogue_srt, project_dialogue)
            else:
                shutil.copy2(dialogue_srt, project_dialogue)
            dialogue_rel = f"草稿/基线/{project_dialogue.name}"

        export_dialogue_rel = None
        cleaned_foreign_ad_count = 0
        if use_foreign_export_track:
            baseline_dir.mkdir(parents=True, exist_ok=True)
            if foreign_dialogue_srt is not None:
                if not args.no_clean_subtitle_ads and foreign_dialogue_items:
                    kept_foreign = [sub for sub in foreign_dialogue_items if not is_subtitle_ad(sub.text)]
                    cleaned_foreign_ad_count = len(foreign_dialogue_items) - len(kept_foreign)
                    if cleaned_foreign_ad_count > 0:
                        foreign_dialogue_items = kept_foreign
                        write_cleaned_srt(project_foreign_dialogue, foreign_dialogue_items)
                    else:
                        shutil.copy2(foreign_dialogue_srt, project_foreign_dialogue)
                else:
                    shutil.copy2(foreign_dialogue_srt, project_foreign_dialogue)
            else:
                project_foreign_dialogue.write_text("", encoding="utf-8-sig", newline="\r\n")
            export_dialogue_rel = f"草稿/基线/{project_foreign_dialogue.name}"

        archived_original_sub: Path | None = None
        if sync_to_source_dir and has_adjacent_srt:
            orig_sub_dir = project_dir / "原始字幕"
            orig_sub_dir.mkdir(parents=True, exist_ok=True)
            archived_target = orig_sub_dir / adjacent_srt.name
            orig_hash = sha256(adjacent_srt)
            shutil.copy2(adjacent_srt, archived_target)
            if sha256(archived_target) != orig_hash:
                raise OSError(f"归档原片旁字幕校验不一致：{archived_target}")
            adjacent_srt.unlink()
            archived_original_sub = archived_target

        baseline_hash = None
        if args.project_mode in {"revision", "patch"}:
            assert baseline_srt is not None
            baseline_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(baseline_srt, project_baseline)
            baseline_hash = sha256(project_baseline)
            write_csv_rows(revision_csv, REVISION_CHANGE_HEADERS)

        notes_template = ASSETS_DIR / "notes-template.md"
        if notes_template.is_file():
            shutil.copy2(notes_template, notes_md)
        else:
            notes_md.write_text("# 看片笔记、人物称谓与画面文字表\n", encoding="utf-8", newline="\n")

        config = {
            "title": title,
            "source_media": str(source_media),
            "project_mode": args.project_mode,
            "genre": args.genre,
            "source_language": args.source_language,
            "include_dialogue": include_dialogue,
            "export_lrc": not args.no_lrc,
            "export_basename": f"{title}_口述影像",
            "sync_candidate_to_source_dir": sync_to_source_dir,
            "sync_delivery_to_source_dir": sync_to_source_dir,
            "archived_original_subtitle": (
                f"原始字幕/{archived_original_sub.name}" if archived_original_sub is not None else None
            ),
            "program_end": args.program_end,
            "dialogue_srt": dialogue_rel,
            "export_dialogue_srt": export_dialogue_rel,
            "working_csv": f"草稿/{working_csv.name}",
            "exception_audit": f"草稿/{exception_csv.name}",
            "sound_audit": f"草稿/{sound_csv.name}",
            "user_acceptance_record": f"草稿/{acceptance_csv.name}",
            "reading_audit": f"草稿/{reading_csv.name}" if args.with_reading_audit else None,
            "baseline_srt": f"草稿/基线/{project_baseline.name}" if baseline_hash else None,
            "baseline_sha256": baseline_hash,
            "revision_change_audit": f"草稿/{revision_csv.name}" if baseline_hash else None,
            "default_candidate_output_dir": "草稿/候选导出",
            "reading_buffer_ms": args.reading_buffer_ms,
            "long_gap_ms": args.long_gap_ms,
            "max_sync_advance_ms": args.max_sync_advance_ms,
            "long_cue_warning_ms": args.long_cue_warning_ms,
            "long_cue_max_ms": args.long_cue_max_ms,
            "dialogue_guard_ms": args.dialogue_guard_ms,
        }
        config_json.write_text(
            json.dumps(config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        genre_info = GENRE_PRESETS[args.genre]
        mode_names = {
            "new": "全片新制（new）",
            "revision": "全片修订（revision）",
            "patch": "局部定点精修（patch）",
        }
        lang_labels = {
            "zh": "中文（仅避让对白，不导出对白字幕）",
            "non-zh": "非中文（导出时混入全量核准中文对白字幕）",
            "mixed": "中外混语（中文对白仅避让不导出，仅导出外文对白的中文字幕）",
        }
        if export_dialogue_rel:
            mix_desc = f"选择性混轨（全片对白轨仅作避让，导出时仅混入外文对白轨 `{export_dialogue_rel}`）"
        elif include_dialogue:
            mix_desc = "开启（导出时自动把核准对白字幕与纯画面口述混轨）"
        else:
            mix_desc = "关闭（仅导出纯画面口述）"
        state_lines = [
            "# 项目状态",
            "",
            f"- 原片只读路径：`{source_media}`",
            f"- 项目模式：{mode_names[args.project_mode]}",
            f"- 片型预设：{genre_info['name']}（{genre_info['focus']}）",
            f"- 原片语言：{lang_labels[args.source_language]}",
            f"- 双轨混轨开关：{mix_desc}",
            f"- 交付格式：SRT（主交付）{'+ LRC' if not args.no_lrc else '（已关闭 LRC）'}；默认文件名前缀 `{title}_口述影像`",
            f"- 原片旁同名同步字幕：{'已开启 → `' + str(adjacent_srt) + '`（草稿与正式版均同步至此，覆盖前旧版自动收进 `草稿/历史备份/`）' if sync_to_source_dir else '未开启'}",
            f"- 原片旁原字幕留底：{f'`原始字幕/{archived_original_sub.name}`（已校验并安全移入项目内）' if archived_original_sub is not None else '无原片旁同名字幕'}",
            f"- 候选字幕导出路径：`{project_dir / '草稿' / '候选导出' / f'{title}_口述影像.srt'}`",
            f"- 正式交付字幕路径：`{delivery_dir / f'{title}_口述影像.srt'}`（确认通过后由 `promote.py` 写入）",
            f"- 全片核准对白轨（用于空档避让）：{f'`{dialogue_rel}`（共 {len(dialogue_items)} 条' + (f'，已自动清理 {cleaned_ad_count} 条下载站广告' if cleaned_ad_count else '') + '；自译或调时请直接维护此副本，原片旁字幕只读）' if dialogue_rel else '尚未提供'}",
            f"- 目标受众与分级：{target_audience}",
            f"- 委托方／平台规范：{platform_spec}",
            f"- 节目硬终点：{f'`{args.program_end}`' if args.program_end else '待核准'}",
            f"- 只读内容基线：{f'`草稿/基线/{project_baseline.name}`（SHA-256 `{baseline_hash}`）' if baseline_hash else '不适用（新制项目）'}",
            f"- 纯画面口述轨：`草稿/{working_csv.name}`（三列精简格式，当前 {len(initial_rows)} 条）",
            f"- 看片笔记与分段进度：`草稿/{notes_md.name}`",
            f"- 同步与例外台账（按需）：`草稿/{exception_csv.name}`",
            f"- 关键原声反查台账（按需）：`草稿/{sound_csv.name}`",
        ]
        if export_dialogue_rel:
            state_lines.append(
                f"- 外文对白导出轨（仅含外文译文）：`{export_dialogue_rel}`（当前 {len(foreign_dialogue_items)} 条"
                + (f"，已清理 {cleaned_foreign_ad_count} 条广告" if cleaned_foreign_ad_count else "")
                + "；中文对白不写入此文件）"
            )
        if baseline_hash:
            state_lines.append(f"- 修订变更记录（Diff 驱动）：`草稿/{revision_csv.name}`")
        if args.with_reading_audit:
            state_lines.append(f"- 实测朗读记录（可选）：`草稿/{reading_csv.name}`")
        state_lines.extend(
            [
                f"- 用户接受记录（晋升正式版必需）：`草稿/{acceptance_csv.name}`",
                "- 当前权威交付：尚未确立（`交付/` 保持空白，确认后用 `scripts/promote.py` 一键安全晋升）",
                "",
                "## 复核进度与待定事项",
                "- 看听核验：" + ("待全片分段核对" if args.project_mode != "patch" else "仅核对指定修改区间（不冒充全片重看）"),
                "- 自动体检（lint_script）与节奏试读：待完成",
                "- 遮屏连听与独立复核：待完成",
                "- 目标用户验收：待目标用户验收",
                "- 用户暂缓／待确认事项：无",
            ]
        )
        state_md.write_text("\n".join(state_lines) + "\n", encoding="utf-8", newline="\n")
    except OSError as error:
        print(f"error: 创建项目失败：{error}", file=sys.stderr)
        return 1

    print(f"PROJECT={project_dir}")
    print(f"CONFIG={config_json}")
    print(f"STATE={state_md}")
    print(f"WORKING_CSV={working_csv}")
    if dialogue_rel:
        print(f"DIALOGUE_SRT={project_dialogue}")
        if cleaned_ad_count:
            print(f"CLEANED_AD_ENTRIES={cleaned_ad_count}")
    if export_dialogue_rel:
        print(f"FOREIGN_DIALOGUE_SRT={project_foreign_dialogue}")
        if cleaned_foreign_ad_count:
            print(f"CLEANED_FOREIGN_AD_ENTRIES={cleaned_foreign_ad_count}")
    print(f"NOTES={notes_md}")
    print(f"EXCEPTION_AUDIT={exception_csv}")
    print(f"SOUND_AUDIT={sound_csv}")
    if baseline_hash:
        print(f"BASELINE_SRT={project_baseline}")
        print(f"REVISION_CHANGE_AUDIT={revision_csv}")
    if args.with_reading_audit:
        print(f"READING_AUDIT={reading_csv}")
    print(f"USER_ACCEPTANCE_RECORD={acceptance_csv}")
    print(f"SYNC_TO_SOURCE_DIR={1 if sync_to_source_dir else 0}")
    if sync_to_source_dir:
        print(f"ADJACENT_SRT={adjacent_srt}")
    if archived_original_sub is not None:
        print(f"ARCHIVED_ORIGINAL_SUBTITLE={archived_original_sub}")
    print(f"CANDIDATE_SRT={project_dir / '草稿' / '候选导出' / f'{title}_口述影像.srt'}")
    print(f"DELIVERY={delivery_dir}")
    print(f"DELIVERY_SRT={delivery_dir / f'{title}_口述影像.srt'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
