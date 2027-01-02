"""Narrative checks are prompts. No test depends on a model reproducing a sentence."""
from pathlib import Path
import sys
import unittest
from tempfile import TemporaryDirectory
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import lint_script
from _common import Entry, Subtitle, ms_to_timecode
from _narrative import narrative_checks
from validate_and_export import report_visual_coverage


def track(*lines):
    return [Entry(i+1, str(i), ms_to_timecode(t), ms_to_timecode(t+900), t, t+900, 900, line)
            for i, line in enumerate(lines) for t in [2000*i]]


NOTES = """## 1. 人物与称谓表
| 阿秋 | 00:00:02.000 | | | 男孩、阿宝 | |
## 6. 覆盖与关键事件
| 00:00:00.750--00:00:04.000 | 抽帧核查 | 未听 | 〔扇子／风扇〕→〔偷笑/坏笑〕→〔开关〕 | | | |
"""


class NarrativeTests(unittest.TestCase):
    def test_marked_words_and_reveal(self):
        items = track("男孩举着扇子。", "阿秋坏笑，按下开关。")
        groups = narrative_checks(items, [], NOTES)
        self.assertTrue(groups["关键画面反查"])
        self.assertFalse(groups["关键事件用词"])
        checked = NOTES.replace("→〔开关〕 | | | |", "→〔开关〕 | | | 反查@00:00:02.250 阿秋偷笑后按开关 |")
        self.assertFalse(any(narrative_checks(items, [Subtitle(1000, 1900, "阿秋！")], checked).values()))
        outside = checked.replace("反查@00:00:02.250", "反查@00:00:00.500")
        self.assertTrue(narrative_checks(items, [], outside)["关键画面反查"])
        items = track("阿秋举着风扇。", "男孩偷笑。", "开关响了。")
        g = narrative_checks(items, [], NOTES)
        self.assertEqual(len(g["称谓与点名"]), 2)
        self.assertFalse(any("未见" in reason for _, reason in g["称谓与点名"]))
        self.assertEqual(len(g["关键事件用词"]), 1)
        self.assertIn("开关", g["关键事件用词"][0][1])
        self.assertNotIn("风扇", g["关键事件用词"][0][1])

    def test_watched_ranges_with_extra_words(self):
        items = track("阿秋举着风扇。", "阿秋偷笑。")
        for mode in ("抽帧核查＋局部放大", "抽帧核查及局部放大", "连续观看（含放大）"):
            notes = NOTES.replace("抽帧核查", mode)
            self.assertIn("开关", narrative_checks(items, [], notes)["关键事件用词"][0][1])
            with TemporaryDirectory() as tmp, redirect_stdout(StringIO()) as out:
                (Path(tmp)/"草稿").mkdir()
                (Path(tmp)/"草稿"/"看片笔记与人物表.md").write_text(notes, encoding="utf-8")
                report_visual_coverage(Path(tmp), 5000, "new")
            self.assertIn("VISUAL_RANGE_LOG=1", out.getvalue())
        for mode in ("未核查", "抽帧核查未完成", "抽帧核查（待补）"):
            self.assertFalse(narrative_checks(items, [], NOTES.replace("抽帧核查", mode))["关键事件用词"])

    def test_name_on_screen_is_not_heard_until_read_out(self):
        notes = "## 1. 人物与称谓表\n| 刘培强 | 00:00:01.000 | | | | |\n"
        def heard(lines, voices=()):
            found = narrative_checks(track(*lines), [Subtitle(1000, 1900, v) for v in voices], notes)["称谓与点名"]
            return [at for at, why in found if "还没听到" in why]
        # 画面上打出了名字，口述没念，或先用名字、后念大字，都要提示
        self.assertEqual(heard(["两人走来。", "刘培强走向破楼。"]), ["00:00:02.000"])
        self.assertEqual(heard(["两人走来。", "刘培强站在碑前，画面打出大字，刘培强。"]), ["00:00:02.000"])
        # 口述念过，或对白叫过（只叫名、不带姓也算），就不提示
        self.assertEqual(heard(["两人走来。", "大字，刘培强，就是年轻人。", "刘培强蹲下。"]), [])
        self.assertEqual(heard(["两人走来。", "刘培强蹲下。"], ["我带培强来看你们"]), [])

    def test_first_heard_cell_with_remarks(self):
        def check(cell, lines=("沈默走来。", "两人坐下。")):
            stats = {}
            row = f"## 1. 人物与称谓表\n| 沈默 | {cell} | | | | |\n"
            return narrative_checks(track(*lines), [], row, stats=stats)["称谓与点名"], stats
        # 时间后面带说明的，一样要核对
        for cell in ("00:00:02.000", "00:00:02.000（同事叫出名字）", "约 00:00:02", "00:00:02,000"):
            self.assertIn("提前使用", check(cell)[0][0][1], cell)
        # 没有名字的人填“无”，不核对。前文点过名的人填零点，不提示“还没听到”
        self.assertEqual(check("无")[0], [])
        self.assertEqual(check("00:00:00.000（前文已点名）")[0], [])
        self.assertTrue(check("00:00:01.000", ("两人坐下。", "沈默走来。"))[0])

    def test_notes_template_matches_the_readers(self):
        """体检和导出按标题找表，模板改了标题或列数，这里要先报错。以前的笔记序号不同，也要认。"""
        template = (Path(__file__).resolve().parents[1]/"assets/notes-template.md").read_text(encoding="utf-8")
        head = next(r for r in template.splitlines() if r.startswith("| 起止 "))
        row = "| 00:00:00.000--00:00:04.000 | 抽帧核查 | 未听 | 〔开关〕 | | | |"
        self.assertEqual(head.count("|"), row.count("|"))
        people = next(r for r in template.splitlines() if r.startswith("| 核准称谓 | 听众"))
        self.assertEqual([c.strip() for c in people.split("|")][5], "尚未揭示前称谓／片内别名")
        filled = template.replace(head, head+"\n| --- | --- | --- | --- | --- | --- | --- |\n"+row)
        for notes in (filled, filled.replace("## 5. 覆盖", "## 6. 覆盖")):
            self.assertIn("开关", narrative_checks(track("他进门。"), [], notes)["关键事件用词"][0][1])
            with TemporaryDirectory() as tmp, redirect_stdout(StringIO()) as out:
                (Path(tmp)/"分析笔记.md").write_text(notes, encoding="utf-8")
                report_visual_coverage(Path(tmp), 4000, "new")
            self.assertIn("VISUAL_RANGE_LOG=1", out.getvalue())

    def test_empty_or_bad_notes_are_nonfatal(self):
        self.assertFalse(any(narrative_checks([], [], NOTES.split("## 6")[0]).values()))
        g = narrative_checks([], [], NOTES.replace("00:00:00.750", "无"))
        self.assertIn("范围", g["关键事件用词"][0][1])

    def test_implicit_subject_and_explicit_actor(self):
        g = narrative_checks(track("阿雪转身。","又抱起娃娃。","瞪着小陈。","忽然一笑。","举起娃娃。"), [], names="阿雪，小陈")
        self.assertEqual(len(g["动作与指代"]), 1)
        self.assertFalse(any(narrative_checks(track("看向窗外。","小陈抱起娃娃。","举起娃娃。"), [], names="小陈").values()))
        self.assertTrue(narrative_checks(track("阿秋跑开。","转身猛推。"), [])["动作与指代"])

    def test_one_actor_may_continue_unnamed(self):
        lines = ("阿雪转身。", "又抱起娃娃。", "忽然一笑。", "举起娃娃。")
        self.assertFalse(narrative_checks(track(*lines), [], names="阿雪，小陈")["动作与指代"])
        crowded = narrative_checks(track("小陈看着阿雪。", *lines[1:]), [], names="阿雪，小陈")
        self.assertEqual(len(crowded["动作与指代"]), 1)

    def test_name_gaps_and_breaks(self):
        items = track("小陈进门。", *(["灯闪了。"]*6))
        self.assertEqual(len(narrative_checks(items, [], names="小陈")["称谓与点名"]), 1)
        self.assertFalse(narrative_checks(items, [Subtitle(1100,1500,"谁呀？")], names="小陈")["称谓与点名"])
        self.assertTrue(narrative_checks(track("小陈进门。","又抱起娃娃。"), [Subtitle(1100,1500,"谁呀？")])["动作与指代"])

    def test_compact_cli_with_mixed_srt(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            draft = folder/"草稿"
            draft.mkdir()
            (draft/"项目配置.json").write_text("{}", encoding="utf-8")
            (draft/"看片笔记与人物表.md").write_text(NOTES, encoding="utf-8")
            dialogue = "1\n00:00:00,800 --> 00:00:01,600\n男孩拿着风扇按开关。\n\n"
            source = dialogue+"2\n00:00:02,000 --> 00:00:03,900\n阿秋坏笑。\n\n"
            srt, voices = folder/"稿子.srt", folder/"对白.srt"
            srt.write_text(source, encoding="utf-8")
            voices.write_text(dialogue, encoding="utf-8")
            args = ["lint_script.py", str(srt), "--dialogue-srt", str(voices), "--project-dir",
                    str(folder), "--names", "阿秋", "--compact"]
            with patch.object(sys, "argv", args), redirect_stdout(StringIO()) as out:
                self.assertEqual(lint_script.main(), 0)
            self.assertIn("DESCRIPTIONS=1", out.getvalue())
            self.assertIn("NARRATIVE_NAMES=1 KEYWORD_RANGES=1", out.getvalue())
            self.assertIn("开关", out.getvalue())
            self.assertNotIn("角色点名时间索引", out.getvalue())
            self.assertIn("角色点名时间索引", (draft/"临时证据/体检明细.md").read_text(encoding="utf-8"))
            self.assertEqual(srt.read_text(encoding="utf-8"), source)

    def lint(self, cues, dialogue, *extra):
        """Return the full report for (start, end, text) cues in milliseconds."""
        def srt(items):
            stamp = lambda t: ms_to_timecode(t).replace(".", ",")
            return "".join(f"{i}\n{stamp(a)} --> {stamp(b)}\n{t}\n\n" for i, (a, b, t) in enumerate(items, 1))
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder/"草稿").mkdir()
            (folder/"草稿/项目配置.json").write_text("{}", encoding="utf-8")
            script, voices = folder/"稿子.srt", folder/"对白.srt"
            script.write_text(srt(cues), encoding="utf-8")
            voices.write_text(srt(dialogue), encoding="utf-8")
            args = ["lint_script.py", str(script), "--dialogue-srt", str(voices),
                    "--project-dir", str(folder), *extra]
            with patch.object(sys, "argv", args), redirect_stdout(StringIO()) as out:
                self.assertEqual(lint_script.main(), 0)
            return out.getvalue()

    def test_harmless_overrun_is_counted_not_listed(self):
        voices = [(9000, 9900, "谁？")]
        text = "阿秋跑到岔路口，钻进了小巷。"
        # 估时约 1.9 秒，窗口只有 1.8 秒，后面空着，不该催人删字。
        report = self.lint([(1000, 2800, text)], voices)
        self.assertIn("仅超显示窗=1 需复核=0 高风险=0", report)
        self.assertNotIn("[仅超显示窗]", report)
        self.assertNotIn(text, self.lint([(1000, 2800, text)], voices, "--compact"))
        # 真的会撞上下一条时仍然列出。
        clash = self.lint([(1000, 2800, text), (2850, 4000, "小梁回头。")], voices, "--compact")
        self.assertIn("[需复核]", clash)

    def test_from_lists_only_this_round_in_full(self):
        cues = [(i * 5000, i * 5000 + 900, f"旧稿第{i}次钻进小巷深处。") for i in range(3)]
        cues += [(i * 5000, i * 5000 + 900, f"新稿第{i}次钻进小巷深处。") for i in range(3, 7)]
        voices = [(i * 5000 + 950, i * 5000 + 1500, "谁？") for i in range(7)]
        whole = self.lint(cues, voices, "--compact")
        self.assertIn("旧稿", whole)
        self.assertNotIn("新稿第6次", whole)
        # 起点就是上一轮末条的结束时间，那一条不能算进来。
        now = self.lint(cues, voices, "--compact", "--from", "00:00:10.900")
        self.assertIn("ROUND_DESCRIPTIONS=4", now)
        self.assertNotIn("旧稿", now)
        for i in range(3, 7):
            self.assertIn(f"新稿第{i}次", now)
        self.assertIn("## 6. 极短窗口预警 共 4 项", now)
        # 紧贴对白这一类举两例，其余只列时间（写的是结束时间）。
        self.assertIn("- 其余：00:00:25.900、00:00:30.900", now)

    def test_from_checks_names_again_in_this_round(self):
        items = track("阿秋进门。", "阿宝坐下。", "阿宝起身。", "阿宝出门。")
        found = narrative_checks(items, None, NOTES, since=4000)["称谓与点名"]
        self.assertTrue(any(at == "00:00:04.000" and "共 2 条" in why for at, why in found), found)

    def test_from_rejects_bad_use(self):
        cue, voice = [(1000, 2800, "阿秋跑了。")], [(9000, 9900, "谁？")]
        for extra in (("--from", "00:00:01.000"), ("--compact", "--from", "第3分钟")):
            with patch.object(sys, "stderr", StringIO()), self.assertRaises(SystemExit):
                self.lint(cue, voice, *extra)

    def test_guard_hint_offers_time_before_words(self):
        roomy = self.lint([(1000, 3000, "阿秋跑了。")], [(3050, 4000, "站住！")])
        self.assertIn("结束时间可直接提前", roomy)
        tight = self.lint([(1000, 1600, "阿秋跑了。")], [(1650, 2600, "站住！")])
        self.assertIn("距下句对白 50ms（", tight)
