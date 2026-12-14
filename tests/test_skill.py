from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import _common  # noqa: E402


def template_header(name: str) -> list[str]:
    with (ASSETS / name).open("r", newline="", encoding="utf-8-sig") as handle:
        return next(csv.reader(handle))


def write_csv(path: Path, template: str, rows: list[list[object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle, lineterminator="\r\n")
        writer.writerow(template_header(template))
        writer.writerows(rows)


def write_srt(path: Path, blocks: list[tuple[int, int, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        for index, (start, end, text) in enumerate(blocks, 1):
            body = text.replace("\n", "\r\n")
            handle.write(
                f"{index}\r\n{_common.ms_to_srt(start)} --> {_common.ms_to_srt(end)}\r\n{body}\r\n\r\n"
            )


class AudioDescriptionV3Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.media_dir = self.base / "原片库"
        self.media_dir.mkdir()
        self.source = self.media_dir / "测试样片.mp4"
        self.source.write_bytes(b"placeholder-media")
        self.workspace = self.base / "工作区"
        self.workspace.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_script(self, script_name: str, *args: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [sys.executable, str(SCRIPTS / script_name), *args],
            cwd=ROOT,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    def test_assets_match_common_schema_and_style_tag_stripping(self) -> None:
        pairs = [
            ("script-template.csv", _common.SCRIPT_HEADERS),
            ("exception-audit-template.csv", _common.EXCEPTION_HEADERS),
            ("sound-audit-template.csv", _common.SOUND_HEADERS),
            ("revision-change-template.csv", _common.REVISION_CHANGE_HEADERS),
            ("reading-audit-template.csv", _common.READING_HEADERS),
            ("user-acceptance-template.csv", _common.ACCEPTANCE_HEADERS),
        ]
        for fname, expected in pairs:
            self.assertEqual(template_header(fname), expected, fname)
        self.assertEqual(_common.reading_units(r"{\an8}（1960年3月）"), 7)
        self.assertEqual(_common.count_clauses("圆点、条纹和方格飞快轮换。"), 1)
        self.assertEqual(_common.count_clauses("甲进门，乙抬头，丙起身离去。"), 3)
        # 6 字按 6.0 字/秒 = 1000ms，句内 1 个逗号 +200ms -> 1200ms
        self.assertEqual(_common.estimate_spoken_ms("甲抬头，乙转身。", ref_cps=6.0), 1200)

    def test_dual_track_mix_on_export_and_optional_no_lrc(self) -> None:
        dialogue = self.base / "原对白.srt"
        write_srt(dialogue, [(4_000, 6_000, "第一行对白\n第二行对白")])
        init = self.run_script(
            "init_project.py",
            str(self.source),
            "--workspace-root",
            str(self.workspace),
            "--title",
            "双轨短片",
            "--genre",
            "animation",
            "--source-language",
            "non-zh",
            "--dialogue-srt",
            str(dialogue),
            "--program-end",
            "00:00:10.000",
            "--no-lrc",
        )
        self.assertEqual(init.returncode, 0, init.stderr)
        proj = self.workspace / "双轨短片-口述影像"
        working = proj / "草稿" / "双轨短片_画面口述.csv"
        write_csv(
            working,
            "script-template.csv",
            [
                ["00:00:00.500", "00:00:02.500", "片名：《海边来信》"],
                ["00:00:06.500", "00:00:08.500", "角色甲推开木门。"],
            ],
        )
        val = self.run_script("validate_and_export.py", "--project-dir", str(proj))
        self.assertEqual(val.returncode, 0, val.stderr)
        self.assertIn("DESCRIPTIONS=2", val.stdout)
        self.assertIn("DIALOGUE_TRACK=1", val.stdout)
        self.assertIn("TOTAL_EXPORTED=3", val.stdout)
        self.assertIn("LRC_EXPORTED=0", val.stdout)
        exported_srt = proj / "草稿" / "候选导出" / "双轨短片_口述影像.srt"
        self.assertTrue(exported_srt.is_file())
        self.assertFalse((proj / "草稿" / "候选导出" / "双轨短片_口述影像.lrc").exists())
        text = exported_srt.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
        self.assertIn("第一行对白\n第二行对白", text)
        self.assertIn("片名：《海边来信》", text)

        # 口述表若误混入对白必须阻断
        write_csv(
            working,
            "script-template.csv",
            [
                ["00:00:00.500", "00:00:02.500", "片名：《海边来信》"],
                ["00:00:04.000", "00:00:06.000", "第一行对白\n第二行对白"],
            ],
        )
        mixed_err = self.run_script("validate_and_export.py", "--project-dir", str(proj))
        self.assertNotEqual(mixed_err.returncode, 0)
        self.assertIn("混入了对白字幕", mixed_err.stderr)

    def test_srt_display_zero_overlap_and_approved_voice_press_exceptions(self) -> None:
        dialogue = self.base / "对白.srt"
        write_srt(dialogue, [(2_000, 4_000, "第一句对白"), (10_000, 12_000, "第二句对白")])
        init = self.run_script(
            "init_project.py",
            str(self.source),
            "--workspace-root",
            str(self.workspace),
            "--title",
            "零重叠测试",
            "--dialogue-srt",
            str(dialogue),
            "--program-end",
            "00:00:15.000",
        )
        self.assertEqual(init.returncode, 0, init.stderr)
        proj = self.workspace / "零重叠测试-口述影像"
        working = proj / "草稿" / "零重叠测试_画面口述.csv"
        exc = proj / "草稿" / "同步与例外台账.csv"

        # 1. 显示时间重叠哪怕极少也必须硬阻断（防读屏重读两遍）
        write_csv(working, "script-template.csv", [["00:00:09.000", "00:00:10.050", "角色甲把竹篮踢下礁石。"]])
        ov = self.run_script("validate_and_export.py", "--project-dir", str(proj))
        self.assertNotEqual(ov.returncode, 0)
        self.assertIn("SRT 显示时间重叠", ov.stderr)

        # 2. 显示提前结束于 09.950（不重叠）+ 登记 获批语音轻压对白 + 获批超上限提前 + 获批延后补述（留呼吸间隔与同空档两条）
        write_csv(
            working,
            "script-template.csv",
            [
                ["00:00:04.300", "00:00:05.800", "角色甲已经把竹篮踢下礁石。"],
                ["00:00:06.000", "00:00:07.500", "海货散落在水边。"],
                ["00:00:08.800", "00:00:09.950", "角色乙大步冲向屋前。"],
            ],
        )
        write_csv(
            exc,
            "exception-audit-template.csv",
            [
                ["EXC_0001", "00:00:04.300", "获批延后补述", "00:00:02.500", "00:00:03.200", "00:00:04.000", 1100, "用户批准", "发生于对白中，对白后留呼吸间隔补述", "通过"],
                ["EXC_0002", "00:00:06.000", "获批延后补述", "00:00:03.200", "00:00:03.800", "00:00:04.000", 2200, "用户批准", "同空档第二条补述", "通过"],
                ["EXC_0003", "00:00:08.800", "获批提前", "00:00:10.000", "00:00:11.000", "不适用", 1200, "用户批准", "宁可同步轻压不远延", "通过"],
                ["EXC_0004", "00:00:08.800", "获批语音轻压对白", "不适用", "不适用", "不适用", "不适用", "用户批准", "显示于对白前50ms结束防重读，语音允许轻压开头", "通过"],
            ],
        )
        ok = self.run_script("validate_and_export.py", "--project-dir", str(proj))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("SRT_DISPLAY_OVERLAP=0", ok.stdout)
        self.assertIn("APPROVED_VOICE_PRESS_DIALOGUE=1", ok.stdout)
        self.assertIn("已批准语音轻压对白 [00:00:08.800]", ok.stderr)

    def test_sound_mapping_and_measured_reading_collision(self) -> None:
        dialogue = self.base / "对白.srt"
        write_srt(dialogue, [(5_000, 7_000, "原片对白")])
        init = self.run_script(
            "init_project.py",
            str(self.source),
            "--workspace-root",
            str(self.workspace),
            "--title",
            "声画实测",
            "--dialogue-srt",
            str(dialogue),
            "--program-end",
            "00:00:12.000",
            "--with-reading-audit",
        )
        self.assertEqual(init.returncode, 0, init.stderr)
        proj = self.workspace / "声画实测-口述影像"
        working = proj / "草稿" / "声画实测_画面口述.csv"
        sound = proj / "草稿" / "关键原声反查台账.csv"
        reading = proj / "草稿" / "实测朗读记录.csv"

        write_csv(
            working,
            "script-template.csv",
            [
                ["00:00:01.000", "00:00:03.500", "角色甲冲过去，扫飞一只铁盆。"],
                ["00:00:07.500", "00:00:09.500", "铁盆翻落在院子里。"],
            ],
        )
        write_csv(
            sound,
            "sound-audit-template.csv",
            [[
                "SND_0001",
                "00:00:01.500",
                "00:00:02.200",
                "金属撞击声",
                "否",
                "连续画面显示角色甲冲过木架扫飞铁盆",
                "主体|对象",
                "主体=角色甲|对象=铁盆",
                "00:00:01.000",
                "口述已覆盖",
                "通过",
            ]],
        )
        write_csv(
            reading,
            "reading-audit-template.csv",
            [
                ["READ_0001", "00:00:01.000", "人工秒表实测", "00:00:01.000", "00:00:02.600", "秒表实测", "通过"],
                ["READ_0002", "00:00:07.500", "人工秒表实测", "00:00:07.500", "00:00:08.500", "秒表实测", "通过"],
            ],
        )
        ok = self.run_script("validate_and_export.py", "--project-dir", str(proj))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("MEASURED_READING_OCCUPANCY=COMPLETE", ok.stdout)

        # 实测占用侵入对白须阻断
        write_csv(
            reading,
            "reading-audit-template.csv",
            [
                ["READ_0001", "00:00:01.000", "人工秒表实测", "00:00:01.000", "00:00:04.900", "过长", "通过"],
                ["READ_0002", "00:00:07.500", "人工秒表实测", "00:00:07.500", "00:00:08.500", "正常", "通过"],
            ],
        )
        bad = self.run_script("validate_and_export.py", "--project-dir", str(proj))
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("实测朗读占用", bad.stderr)

    def test_patch_mode_diff_fidelity_and_promote_with_auto_backup(self) -> None:
        dialogue = self.base / "原对白.srt"
        write_srt(dialogue, [(3_100, 3_900, "喂！")])
        # 混合基线 SRT（含 1 条对白 + 2 条口述）
        baseline = self.base / "混合旧稿.srt"
        write_srt(
            baseline,
            [
                (1_000, 3_000, "角色甲站在院子里。"),
                (3_100, 3_900, "喂！"),
                (4_500, 6_500, "角色乙看着桌上的碗。"),
            ],
        )
        # 在原片旁先放一个旧同名 SRT，测试 promote --sync-to-source-dir 自动备份它
        adjacent = self.source.with_suffix(".srt")
        write_srt(adjacent, [(1_000, 2_000, "原片旁旧版字幕")])

        init = self.run_script(
            "init_project.py",
            str(self.source),
            "--workspace-root",
            str(self.workspace),
            "--title",
            "定点精修",
            "--project-mode",
            "patch",
            "--source-language",
            "non-zh",
            "--dialogue-srt",
            str(dialogue),
            "--baseline-srt",
            str(baseline),
            "--program-end",
            "00:00:10.000",
        )
        self.assertEqual(init.returncode, 0, init.stderr)
        proj = self.workspace / "定点精修-口述影像"
        working = proj / "草稿" / "定点精修_画面口述.csv"
        changes = proj / "草稿" / "修订变更记录.csv"

        # 验证初始化已自动剔除对白，仅预填了 2 条纯口述
        entries, errs = _common.load_working_csv(working)
        self.assertEqual(errs, [])
        self.assertEqual(len(entries), 2)

        # 修改第 2 条，新增 1 条；第 1 条未动
        write_csv(
            working,
            "script-template.csv",
            [
                ["00:00:01.000", "00:00:03.000", "角色甲站在院子里。"],
                ["00:00:04.500", "00:00:06.500", "角色乙低头看着桌上的铁碗。"],
                ["00:00:07.500", "00:00:09.000", "院门缓缓关上。"],
            ],
        )
        write_csv(
            changes,
            "revision-change-template.csv",
            [
                ["CHG_0001", "改写", "00:00:04.400", "00:00:06.600", "00:00:04.500--00:00:06.500", "00:00:04.500", "原分辨率核验为铁碗且低头看", "修正道具材质", "不需要", "通过"],
                ["CHG_0002", "新增", "00:00:07.400", "00:00:09.100", "不适用", "00:00:07.500", "连续画面显示院门关上", "旧稿漏记结尾状态", "不需要", "通过"],
            ],
        )
        val = self.run_script("validate_and_export.py", "--project-dir", str(proj))
        self.assertEqual(val.returncode, 0, val.stderr)
        self.assertIn("SCOPE=PATCH_TARGETED_ONLY", val.stdout)
        self.assertIn("BASELINE_UNCHANGED_AUTO_VERIFIED=1", val.stdout)

        # 使用 promote.py 一键晋升并自动备份原片旁旧版
        promo = self.run_script(
            "promote.py",
            "--project-dir",
            str(proj),
            "--source",
            "用户听审确认通过",
            "--sync-to-source-dir",
        )
        self.assertEqual(promo.returncode, 0, promo.stderr)
        self.assertIn("AUTHORITY_STATUS=AUTHORITATIVE_USER_ACCEPTED", promo.stdout)
        self.assertIn("SYNCED_ADJACENT_SRT=", promo.stdout)
        self.assertIn("BACKUP_SAVED=", promo.stdout)
        self.assertTrue((proj / "交付" / "定点精修_口述影像.srt").is_file())
        self.assertIn("铁碗", adjacent.read_text(encoding="utf-8-sig"))
        backups = list((proj / "草稿" / "历史备份").glob("测试样片.backup-*.srt"))
        self.assertEqual(len(backups), 1)
        self.assertIn("原片旁旧版字幕", backups[0].read_text(encoding="utf-8-sig"))

    def test_build_slot_map_srt_to_csv_and_lint_script(self) -> None:
        dialogue = self.base / "对白.srt"
        write_srt(dialogue, [(2_000, 2_500, "妈妈！"), (8_000, 10_000, "快过来吃饭。")])

        slot_out = self.base / "空档地图.md"
        sm = self.run_script(
            "build_slot_map.py",
            "--dialogue-srt",
            str(dialogue),
            "--program-end",
            "00:00:14.000",
            "-o",
            str(slot_out),
        )
        self.assertEqual(sm.returncode, 0, sm.stderr)
        self.assertIn("SHORT_DIALOGUES=1", sm.stdout)
        slot_md = slot_out.read_text(encoding="utf-8")
        self.assertIn("妈妈！", slot_md)
        self.assertIn("快过来吃饭。", slot_md)
        self.assertIn("篇幅提示", slot_md)
        self.assertIn("常规·单节拍精简", slot_md)
        self.assertIn("较长·按拍拆条/可留白", slot_md)

        # srt_to_csv --exclude-dialogue-srt 提取纯口述
        mixed_srt = self.base / "混合.srt"
        write_srt(
            mixed_srt,
            [
                (1_000, 1_900, "他似乎把杯子递给她。"),
                (2_000, 2_500, "妈妈！"),
                (2_600, 7_950, "他停在门边。"),
            ],
        )
        pure_csv = self.base / "纯口述.csv"
        conv = self.run_script(
            "srt_to_csv.py",
            str(mixed_srt),
            "-o",
            str(pure_csv),
            "--exclude-dialogue-srt",
            str(dialogue),
        )
        self.assertEqual(conv.returncode, 0, conv.stderr)
        self.assertIn("TOTAL_ROWS=2", conv.stdout)
        self.assertIn("EXCLUDED_DIALOGUE_ROWS=1", conv.stdout)

        # lint_script 检出疑似暗空白（2.6s--7.95s 共 5.35s 仅 5 字）、防重读（距 8.0s 仅 50ms）、极短对白（妈妈 500ms）、对白后首条代词与轻压对白
        lint = self.run_script("lint_script.py", str(pure_csv), "--dialogue-srt", str(dialogue))
        self.assertEqual(lint.returncode, 0, lint.stderr)
        self.assertIn("疑似“暗空白”提醒", lint.stdout)
        self.assertIn("00:00:02.600--00:00:07.950", lint.stdout)
        self.assertIn("距下句对白 50ms", lint.stdout)
        self.assertIn("极短对白字幕提醒", lint.stdout)
        self.assertIn("疑似语音轻压下句对白", lint.stdout)
        self.assertIn("[对白后首条代词] [00:00:02.600]", lint.stdout)

        # 无对白模式下也能检出超长句/多分句、注水词、疑似读不完撞下条口述，且章节序号连续不跳号
        dense_csv = self.base / "无对白超载.csv"
        write_csv(
            dense_csv,
            "script-template.csv",
            [
                [
                    "00:00:01.000",
                    "00:00:03.500",
                    "地下室角落的鼠洞口垒着沙袋，立着标牌写着就是这里，小鼠钻进洞口，花猫扑到洞口前张望。",
                ],
                ["00:00:03.700", "00:00:05.500", "年轻女子伸手换了台，低头不语。"],
            ],
        )
        lint_nd = self.run_script("lint_script.py", str(dense_csv))
        self.assertEqual(lint_nd.returncode, 0, lint_nd.stderr)
        self.assertIn("## 4. 超长句／多分句瘦身候选", lint_nd.stdout)
        self.assertIn("4分句", lint_nd.stdout)
        self.assertIn("## 5. 常见注水套话与冗余过程词提醒", lint_nd.stdout)
        self.assertIn("伸手换", lint_nd.stdout)
        self.assertIn("低头不语", lint_nd.stdout)
        self.assertIn("[疑似读不完撞下条口述] [00:00:01.000]", lint_nd.stdout)
        self.assertIn("## 8. 紧贴下句对白／防读屏重读提醒", lint_nd.stdout)
        self.assertIn("## 9. 疑似读不完／撞下条口述或语音轻压下句对白提醒", lint_nd.stdout)
        self.assertIn("## 10. 极短对白字幕提醒", lint_nd.stdout)
        self.assertIn("## 11. 单位／秒密度最高", lint_nd.stdout)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "环境未安装 ffmpeg/ffprobe")
    def test_media_tools_end_to_end_inspect_contact_sheet_and_audio_radar(self) -> None:
        sample_mp4 = self.base / "synthetic.mp4"
        # 合成 3 秒视频，音频在 1.5s-2.0s 有一段高音量脉冲，验证 analyze_audio peaks 准确抓出
        gen = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=duration=3:size=320x240:rate=10",
                "-f",
                "lavfi",
                "-i",
                "aevalsrc='if(between(t,1.5,2.0),0.8*sin(2*PI*660*t),0.005*sin(2*PI*220*t))':d=3:s=44100",
                "-pix_fmt",
                "yuv420p",
                str(sample_mp4),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(gen.returncode, 0, gen.stderr)

        insp = self.run_script("inspect_media.py", str(sample_mp4))
        self.assertEqual(insp.returncode, 0, insp.stderr)
        self.assertIn("320x240", insp.stdout)

        sheet = self.base / "sheet.jpg"
        ext = self.run_script(
            "extract_contact_sheet.py",
            str(sample_mp4),
            "--start",
            "00:00:00.000",
            "--end",
            "00:00:02.000",
            "-o",
            str(sheet),
            "--fps",
            "2",
            "--columns",
            "2",
            "--tile-width",
            "160",
            "--quality",
            "6",
        )
        self.assertEqual(ext.returncode, 0, ext.stderr)
        self.assertTrue(sheet.is_file())
        self.assertIn("SIZE_BYTES=", ext.stdout)

        peaks = self.run_script(
            "analyze_audio.py",
            "peaks",
            str(sample_mp4),
            "--threshold-db",
            "-10",
        )
        self.assertEqual(peaks.returncode, 0, peaks.stderr)
        self.assertIn("PEAK_0001", peaks.stdout)
        self.assertIn("00:00:01.", peaks.stdout)

        clip_wav = self.base / "clip.wav"
        clip = self.run_script(
            "analyze_audio.py",
            "clip",
            str(sample_mp4),
            "--start",
            "00:00:01.000",
            "--end",
            "00:00:02.500",
            "-o",
            str(clip_wav),
            "--audio-only",
        )
        self.assertEqual(clip.returncode, 0, clip.stderr)
        self.assertTrue(clip_wav.is_file())
        self.assertGreater(clip_wav.stat().st_size, 1000)
        self.assertIn("PROFILE=ai-review-slim", clip.stdout)
        self.assertIn("SIZE_BYTES=", clip.stdout)

        # 验证低码率 .m4a 纯音频与瘦身视频切片 .mp4 均可用，且 --max-seconds 保护生效
        clip_m4a = self.base / "clip.m4a"
        m4a_res = self.run_script(
            "analyze_audio.py",
            "clip",
            str(sample_mp4),
            "--start",
            "00:00:00.500",
            "--end",
            "00:00:02.500",
            "-o",
            str(clip_m4a),
            "--audio-only",
        )
        self.assertEqual(m4a_res.returncode, 0, m4a_res.stderr)
        self.assertTrue(clip_m4a.is_file())
        self.assertLess(clip_m4a.stat().st_size, clip_wav.stat().st_size)

        clip_mp4 = self.base / "slim.mp4"
        mp4_res = self.run_script(
            "analyze_audio.py",
            "clip",
            str(sample_mp4),
            "--start",
            "00:00:00.000",
            "--end",
            "00:00:02.000",
            "-o",
            str(clip_mp4),
        )
        self.assertEqual(mp4_res.returncode, 0, mp4_res.stderr)
        self.assertTrue(clip_mp4.is_file())
        self.assertIn("PROFILE=ai-review-slim", mp4_res.stdout)

        too_long = self.run_script(
            "analyze_audio.py",
            "clip",
            str(sample_mp4),
            "--start",
            "00:00:00.000",
            "--end",
            "00:00:02.500",
            "-o",
            str(self.base / "blocked.mp4"),
            "--max-seconds",
            "1",
        )
        self.assertNotEqual(too_long.returncode, 0)
        self.assertIn("--max-seconds", too_long.stderr)

    def test_default_project_in_source_dir_archives_original_subtitle_and_syncs_adjacent(self) -> None:
        ep_dir = self.base / "剧集文件夹"
        ep_dir.mkdir()
        ep_mp4 = ep_dir / "02.mp4"
        ep_mp4.write_bytes(b"placeholder-ep2")
        ep_orig_srt = ep_dir / "02.srt"
        write_srt(
            ep_orig_srt,
            [
                (500, 1_500, "点击播放,字幕即现。\ntryray.app"),
                (4_000, 6_000, "原片原始对白"),
            ],
        )

        # 省略 --workspace-root：项目默认收拢建在 <原片目录>/<原片父目录名>口述影像工程/<集数>/，
        # 自动收走原片旁旧字幕进 原始字幕/（只读留底），核准对白轨自动清理广告，并开启草稿/正式版自动同步原片旁
        init = self.run_script(
            "init_project.py",
            str(ep_mp4),
            "--source-language",
            "non-zh",
            "--program-end",
            "00:00:12.000",
            "--no-lrc",
        )
        self.assertEqual(init.returncode, 0, init.stderr)
        self.assertIn("SYNC_TO_SOURCE_DIR=1", init.stdout)
        self.assertIn("ARCHIVED_ORIGINAL_SUBTITLE=", init.stdout)
        self.assertIn("CLEANED_AD_ENTRIES=1", init.stdout)

        proj = ep_dir / "剧集文件夹口述影像工程" / "02"
        self.assertTrue(proj.is_dir())
        archived = proj / "原始字幕" / "02.srt"
        self.assertTrue(archived.is_file())
        self.assertIn("tryray.app", archived.read_text(encoding="utf-8-sig"))
        self.assertFalse(ep_orig_srt.exists())
        approved_sub = proj / "草稿" / "基线" / "核准对白字幕.srt"
        self.assertTrue(approved_sub.is_file())
        self.assertNotIn("tryray.app", approved_sub.read_text(encoding="utf-8-sig"))
        self.assertIn("原片原始对白", approved_sub.read_text(encoding="utf-8-sig"))

        working = proj / "草稿" / "02_画面口述.csv"
        write_csv(working, "script-template.csv", [["00:00:01.000", "00:00:03.000", "角色甲推开木门。"]])
        v1 = self.run_script("validate_and_export.py", "--project-dir", str(proj))
        self.assertEqual(v1.returncode, 0, v1.stderr)
        self.assertIn("SYNCED_ADJACENT_SRT=", v1.stdout)
        self.assertTrue(ep_orig_srt.is_file())
        self.assertIn("角色甲推开木门。", ep_orig_srt.read_text(encoding="utf-8-sig"))
        self.assertIn("原片原始对白", ep_orig_srt.read_text(encoding="utf-8-sig"))

        # 修改草稿再导出 + 晋升正式版：旧草稿自动收进 草稿/历史备份/，原片旁更新为正式版
        write_csv(working, "script-template.csv", [["00:00:01.000", "00:00:03.000", "角色甲缓缓推开木门。"]])
        promo = self.run_script("promote.py", "--project-dir", str(proj), "--source", "用户试听确认")
        self.assertEqual(promo.returncode, 0, promo.stderr)
        self.assertIn("SYNCED_ADJACENT_SRT=", promo.stdout)
        self.assertIn("角色甲缓缓推开木门。", ep_orig_srt.read_text(encoding="utf-8-sig"))
        backups = list((proj / "草稿" / "历史备份").glob("02.backup-*.srt"))
        self.assertEqual(len(backups), 1)
        self.assertIn("角色甲推开木门。", backups[0].read_text(encoding="utf-8-sig"))

    def test_mixed_language_avoids_chinese_and_exports_only_foreign_dialogue(self) -> None:
        full_dialogue = self.base / "全片中英对白.srt"
        write_srt(
            full_dialogue,
            [
                (2_000, 4_000, "今天天气不错。"),
                (7_000, 9_000, "很高兴见到你。"),
            ],
        )
        foreign_only = self.base / "仅外文译文.srt"
        write_srt(foreign_only, [(7_000, 9_000, "很高兴见到你。")])

        init = self.run_script(
            "init_project.py",
            str(self.source),
            "--workspace-root",
            str(self.workspace),
            "--title",
            "混语电影",
            "--source-language",
            "mixed",
            "--dialogue-srt",
            str(full_dialogue),
            "--foreign-dialogue-srt",
            str(foreign_only),
            "--program-end",
            "00:00:12.000",
            "--no-lrc",
        )
        self.assertEqual(init.returncode, 0, init.stderr)
        self.assertIn("FOREIGN_DIALOGUE_SRT=", init.stdout)
        proj = self.workspace / "混语电影-口述影像"
        working = proj / "草稿" / "混语电影_画面口述.csv"

        # 1. 空档地图必须同时避开中文对白与外文对白
        slot_md_path = proj / "草稿" / "临时证据" / "空档地图.md"
        sm = self.run_script("build_slot_map.py", "--project-dir", str(proj), "-o", str(slot_md_path))
        self.assertEqual(sm.returncode, 0, sm.stderr)
        slot_text = slot_md_path.read_text(encoding="utf-8")
        self.assertIn("今天天气不错。", slot_text)
        self.assertIn("很高兴见到你。", slot_text)

        # 2. 口述若压到中文对白（尽管中文不导出），仍必须被零重叠门禁拦截
        write_csv(
            working,
            "script-template.csv",
            [["00:00:01.000", "00:00:02.500", "角色甲推门走进客厅。"]],
        )
        ov_zh = self.run_script("validate_and_export.py", "--project-dir", str(proj))
        self.assertNotEqual(ov_zh.returncode, 0)
        self.assertIn("SRT 显示时间重叠", ov_zh.stderr)

        # 3. 避开全部对白后导出：SRT 仅包含口述 + 外文译文，不包含中文对白
        write_csv(
            working,
            "script-template.csv",
            [
                ["00:00:00.500", "00:00:01.800", "角色甲推门走进客厅。"],
                ["00:00:04.500", "00:00:06.500", "外国客人在桌边起身握手。"],
            ],
        )
        ok = self.run_script("validate_and_export.py", "--project-dir", str(proj))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("EXPORT_DIALOGUE_MODE=FOREIGN_ONLY", ok.stdout)
        self.assertIn("DIALOGUE_TRACK=2", ok.stdout)
        self.assertIn("EXPORT_DIALOGUE_TRACK=1", ok.stdout)
        self.assertIn("TOTAL_EXPORTED=3", ok.stdout)
        exported_text = (proj / "草稿" / "候选导出" / "混语电影_口述影像.srt").read_text(encoding="utf-8-sig")
        self.assertIn("角色甲推门走进客厅。", exported_text)
        self.assertIn("外国客人在桌边起身握手。", exported_text)
        self.assertIn("很高兴见到你。", exported_text)
        self.assertNotIn("今天天气不错。", exported_text)

        # 4. 未预先提供外文对白时，mixed 模式应自动建空白外文轨且可正常导出
        init_empty = self.run_script(
            "init_project.py",
            str(self.source),
            "--workspace-root",
            str(self.workspace),
            "--title",
            "混语空外文",
            "--source-language",
            "mixed",
            "--dialogue-srt",
            str(full_dialogue),
            "--program-end",
            "00:00:12.000",
            "--no-lrc",
        )
        self.assertEqual(init_empty.returncode, 0, init_empty.stderr)
        proj2 = self.workspace / "混语空外文-口述影像"
        self.assertTrue((proj2 / "草稿" / "基线" / "外文对白字幕.srt").is_file())
        write_csv(
            proj2 / "草稿" / "混语空外文_画面口述.csv",
            "script-template.csv",
            [["00:00:00.500", "00:00:01.800", "角色甲推门走进客厅。"]],
        )
        ok2 = self.run_script("validate_and_export.py", "--project-dir", str(proj2))
        self.assertEqual(ok2.returncode, 0, ok2.stderr)
        self.assertIn("EXPORT_DIALOGUE_TRACK=0", ok2.stdout)
        self.assertIn("TOTAL_EXPORTED=1", ok2.stdout)


if __name__ == "__main__":
    unittest.main()
