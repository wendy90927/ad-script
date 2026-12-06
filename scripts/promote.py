#!/usr/bin/env python3
"""Safely promote an accepted candidate to formal delivery (auto-hash, auto-backup, verified export)."""

from __future__ import annotations

import argparse
import csv
import io
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    ACCEPTANCE_HEADERS,
    load_project_config,
    resolve_project_path,
    sha256,
    write_csv_rows,
)

VALIDATOR = Path(__file__).resolve().parent / "validate_and_export.py"


def backup_existing(target: Path, backup_dir: Path, stamp: str) -> Path | None:
    if not target.is_file():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / f"{target.stem}.backup-{stamp}{target.suffix}"
    shutil.copy2(target, dest)
    return dest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", type=Path, required=True, help="项目目录")
    parser.add_argument("--source", required=True, help="用户接受来源说明（如“用户听审确认通过”）")
    parser.add_argument("--scope", default="当前候选整体", help="接受范围说明（默认：当前候选整体）")
    parser.add_argument(
        "--sync-to-source-dir",
        action="store_true",
        help="经用户明确授权后，同步复制为原片旁的同名 SRT（覆盖前自动备份旧版到草稿/历史备份）",
    )
    args = parser.parse_args()

    project_dir = args.project_dir.expanduser().resolve(strict=False)
    config_path = project_dir / "草稿" / "项目配置.json"
    try:
        config = load_project_config(config_path)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    working_csv = resolve_project_path(project_dir, config.get("working_csv"))
    acceptance_csv = resolve_project_path(project_dir, config.get("user_acceptance_record"))
    if working_csv is None or not working_csv.is_file():
        print(f"error: 找不到候选工作表：{working_csv}", file=sys.stderr)
        return 1
    if acceptance_csv is None:
        acceptance_csv = project_dir / "草稿" / "用户接受记录.csv"

    delivery_dir = project_dir / "交付"
    backup_dir = project_dir / "草稿" / "历史备份"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate_hash = sha256(working_csv)

    # 读取已有接受记录，若相同哈希+目录已存在则避免重复追加
    existing_rows: list[list[str]] = []
    if acceptance_csv.is_file():
        raw = acceptance_csv.read_text(encoding="utf-8-sig")
        reader = csv.DictReader(io.StringIO(raw, newline=""))
        if reader.fieldnames == ACCEPTANCE_HEADERS:
            for row in reader:
                existing_rows.append([(row.get(h) or "").strip() for h in ACCEPTANCE_HEADERS])

    already_matched = any(
        row[1].upper() == candidate_hash
        and str(Path(row[6]).expanduser().resolve(strict=False)).casefold()
        == str(delivery_dir.resolve(strict=False)).casefold()
        and row[2] == "已接受"
        and row[7] == "通过"
        for row in existing_rows
    )
    if not already_matched:
        next_id = f"ACCEPT_{len(existing_rows) + 1:04d}"
        now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
        existing_rows.append(
            [
                next_id,
                candidate_hash,
                "已接受",
                args.source.strip(),
                now_iso,
                args.scope.strip(),
                str(delivery_dir.resolve(strict=False)),
                "通过",
            ]
        )
        write_csv_rows(acceptance_csv, ACCEPTANCE_HEADERS, existing_rows)

    # 先备份 交付/ 里已有旧版（若有）
    backed_up: list[Path] = []
    if delivery_dir.is_dir():
        for existing_file in sorted(delivery_dir.iterdir()):
            if existing_file.is_file():
                saved = backup_existing(existing_file, backup_dir, stamp)
                if saved:
                    backed_up.append(saved)

    # 运行正式权威校验与导出
    completed = subprocess.run(
        [
            sys.executable,
            str(VALIDATOR),
            "--project-dir",
            str(project_dir),
            "--export-kind",
            "authoritative",
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.stderr:
        sys.stderr.write(completed.stderr)
    if completed.returncode != 0:
        return completed.returncode

    sys.stdout.write(completed.stdout)

    # 同步为原片旁同名 SRT（项目配置开启 sync_delivery_to_source_dir 或显式传 --sync-to-source-dir 时；覆盖前先自动备份旧版）
    should_sync_adjacent = args.sync_to_source_dir or bool(config.get("sync_delivery_to_source_dir", False))
    if should_sync_adjacent:
        source_media_raw = config.get("source_media")
        if not source_media_raw:
            print("error: 项目配置缺少 source_media，无法同步到原片旁", file=sys.stderr)
            return 1
        source_media = Path(str(source_media_raw))
        export_basename = config.get("export_basename") or "口述影像"
        formal_srt = delivery_dir / f"{export_basename}.srt"
        if not formal_srt.is_file():
            print(f"error: 找不到刚导出的正式 SRT：{formal_srt}", file=sys.stderr)
            return 1
        adjacent_srt = source_media.with_suffix(".srt")
        saved_adj = backup_existing(adjacent_srt, backup_dir, stamp)
        if saved_adj:
            backed_up.append(saved_adj)
        shutil.copy2(formal_srt, adjacent_srt)
        print(f"SYNCED_ADJACENT_SRT={adjacent_srt}")

    for b in backed_up:
        print(f"BACKUP_SAVED={b}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
