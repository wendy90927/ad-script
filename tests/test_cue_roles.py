"""类型标记：固定向量、按来源标类型、修改旧稿时分开口述和译文。"""
import contextlib
import csv
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import init_project
import srt_to_csv
import validate_and_export as export
from _common import ROLE_MARKERS, Subtitle, load_srt, load_working_csv, role_of, write_srt

VECTORS = {
    "description": "010010000101101001011001010010000000000100000001",
    "subtitle": "010010000101101001011001010010000000000100000010",
}
D, S = ROLE_MARKERS["description"], ROLE_MARKERS["subtitle"]
AD = (1000, 3000, "她把信封放到桌上。")
LINE = (4000, 5000, "明天在车站见。\n别迟到。")


def tc(ms):
    return export.ms_to_srt(ms)


def srt(*cues):
    return "".join(f"{i}\r\n{tc(a)} --> {tc(b)}{mark}\r\n{text}\r\n\r\n" for i, (a, b, text, mark) in enumerate(cues, 1))


class ReadingTests(unittest.TestCase):
    """文件格式有小毛病时，不能悄悄丢字或丢时间。"""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "文件"

    def read(self, text):
        self.path.write_text(text, encoding="utf-8")
        return [(c.start_ms, c.end_ms, c.text, c.role) for c in load_srt(self.path)]

    def test_missing_blank_line(self):
        a, b, c = (f"00:00:0{i},000 --> 00:00:0{i},900" for i in (1, 2, 3))
        want = [(1000, 1900, "第一句。", None), (2000, 2900, "第二句。", None), (3000, 3900, "第三句。", None)]
        for gap in ("\n", "\n \n", "\n\n"):
            self.assertEqual(self.read(f"1\n{a}\n第一句。{gap}2\n{b}\n第二句。{gap}3\n{c}\n第三句。\n"), want)
        self.assertEqual(self.read(f"1\n{a}\n第一句。\n{b}\n第二句。\n"), want[:2])   # 后一条没有序号
        self.assertEqual(self.read(f"1\n{a}\n倒数\n3\n"), [(1000, 1900, "倒数\n3", None)])   # 文字里的数字不动
        self.assertEqual([x[3] for x in self.read(f"1\n{a}{D}\n第一句。\n2\n{b}{S}\n第二句。\n")], ["description", "subtitle"])

    def test_extra_csv_column(self):
        def errors(text):
            self.path.write_text("开始时间,结束时间,口述文案\n" + f"00:00:01.000,00:00:02.000,{text}\n", encoding="utf-8")
            return load_working_csv(self.path)[1]
        self.assertIn("第 2 行多了一列，多出的是“小陈进门。”", errors("阿雪开门。,小陈进门。")[0])
        self.assertEqual(errors('"阿雪开门。,小陈进门。"'), [])


class MarkerTests(unittest.TestCase):
    def test_vectors(self):
        for role, bits in VECTORS.items():
            self.assertEqual(ROLE_MARKERS[role], "\t\t" + bits.replace("0", " ").replace("1", "\t") + "\t\t")
            self.assertEqual(role_of(ROLE_MARKERS[role]), role)
        unknown_version = "\t\t" + VECTORS["subtitle"][:32].replace("0", " ").replace("1", "\t") + "      \t " + "      \t " + "\t\t"
        for bad in ("", " " * 52, D[:-1], D[1:], S + " ", unknown_version):
            self.assertIsNone(role_of(bad))

    def test_output_marks_only_mixed_scripts(self):
        with tempfile.TemporaryDirectory() as temp:
            pure = [Subtitle(*AD, "description")]
            path, lrc = export.write_and_verify_outputs(pure, Path(temp), "纯口述", True, 3)
            self.assertEqual(path.read_bytes().decode("utf-8-sig"), srt((*AD, "")))
            self.assertNotIn("\t", lrc.read_text(encoding="utf-8-sig"))
            mixed = [*pure, Subtitle(*LINE, "subtitle")]
            for _ in range(2):   # 反复导出不会累加
                path, lrc = export.write_and_verify_outputs(mixed, Path(temp), "混合", True, 3)
                mixed = load_srt(path)
            raw = path.read_bytes().decode("utf-8-sig")
            self.assertEqual(raw, srt((*AD, D), (AD[0] + 3000, 5000, LINE[2].replace("\n", "\r\n"), S)))
            self.assertEqual([c.role for c in mixed], ["description", "subtitle"])
            self.assertEqual(lrc.read_text(encoding="utf-8-sig").splitlines(),
                             [f"[00:01.000]{D}{AD[2]}", f"[00:04.000]{S}明天在车站见。；别迟到。"])

    def test_continuation_rejects_swapped_type(self):
        for cut in (0, 9000):
            old = [Subtitle(*AD, "description")]
            self.assertTrue(export.match_continuation(old, [Subtitle(*AD, "subtitle")], cut)[1])
            self.assertFalse(export.match_continuation([Subtitle(*AD)], [Subtitle(*AD, "subtitle")], cut)[1])


class ProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "片").mkdir()
        self.work = self.root / "工作区"
        self.work.mkdir()
        self.video = self.root / "片" / "短片.mp4"
        self.video.write_bytes(b"x")

    def run_main(self, module, *argv):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["x", *map(str, argv)]), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = module.main()
        return code, out.getvalue(), err.getvalue()

    def init(self, *extra):
        code, out, err = self.run_main(init_project, self.video, "--title", "短片", "--workspace-root", self.work,
                                       "--program-end", "00:00:10.000", "--no-sync-to-source-dir", *extra)
        self.assertEqual(code, 0, err)
        return next(self.work.glob("*-口述影像"))

    def rows(self, project):
        with (project / "短片_画面口述.csv").open(encoding="utf-8-sig", newline="") as handle:
            return list(csv.reader(handle))[1:]

    def export(self, project):
        result = self.work / "成稿.srt"
        code, out, err = self.run_main(export, "--project-dir", project, "--compact", "--no-lrc", "--desktop-result", result)
        self.assertEqual(code, 0, err)
        return load_srt(result), out, err

    def dialogue(self, name, *cues):
        path = self.root / name
        write_srt(path, [Subtitle(*c) for c in cues])
        return path

    def write_ad(self, project, *cues):
        rows = [[export.ms_to_timecode(a), export.ms_to_timecode(b), t] for a, b, t in cues]
        with (project / "短片_画面口述.csv").open("a", encoding="utf-8", newline="") as handle:
            csv.writer(handle).writerows(rows)

    def test_each_language(self):
        chinese = (6000, 7000, "你好。")
        both = self.dialogue("全部.srt", LINE, chinese)
        part = self.dialogue("译文.srt", LINE)
        for args, roles in (
            (("--source-language", "zh"), [None]),
            (("--source-language", "non-zh"), ["description", "subtitle", "subtitle"]),
            (("--source-language", "mixed", "--foreign-dialogue-srt", part), ["description", "subtitle"]),
            (("--source-language", "mixed"), [None]),
        ):
            with self.subTest(args=args):
                project = self.init("--dialogue-srt", both, *args)
                self.write_ad(project, AD)
                cues, out, _ = self.export(project)
                self.assertEqual([c.role for c in cues], roles)
                self.assertIn("CUE_ROLES=NONE" if roles == [None] else "CUE_ROLES=description:1", out)
                shutil.rmtree(project)

    def test_revision_keeps_edited_translation(self):
        original = self.dialogue("原对白.srt", LINE)
        edited = (4100, 5000, "明天车站见，别迟到。")
        old = self.root / "旧稿.srt"
        old.write_text(srt((*AD, D), (*edited, S)), encoding="utf-8-sig", newline="")
        project = self.init("--source-language", "non-zh", "--dialogue-srt", original,
                            "--project-mode", "revision", "--baseline-srt", old)
        self.assertEqual([r[2] for r in self.rows(project)], [AD[2]])
        cues, _, err = self.export(project)
        self.assertEqual([(c.start_ms, c.end_ms, c.text, c.role) for c in cues],
                         [(*AD, "description"), (*edited, "subtitle")])
        self.assertNotIn("对白译文已改动", err)
        config = json.loads((project / "项目配置.json").read_text(encoding="utf-8"))
        self.assertFalse(config["include_dialogue"])
        # 译文不见了要提醒
        write_srt(project / config["export_dialogue_srt"], [])
        self.assertIn("1 条对白译文已改动或缺失", self.export(project)[2])

    def test_in_place_project_is_flat(self):
        """桌面版：工程就是工作文件夹，只有用到的文件，交回时不多存一份。"""
        voices = self.dialogue("对白.srt", LINE)
        def start(*extra):
            code, out, err = self.run_main(init_project, self.video, "--title", "短片", "--workspace-root", self.work, "--in-place",
                                           "--program-end", "00:00:10.000", "--no-sync-to-source-dir", *extra)
            return code, dict(x.split("=", 1) for x in out.splitlines()), err
        code, out, err = start("--dialogue-srt", voices)
        self.assertEqual((code, out.get("PROJECT")), (0, str(self.work.resolve())), err)
        self.assertEqual({p.name for p in self.work.iterdir()}, {"短片_画面口述.csv", "分析笔记.md", "制作进度.md", "项目配置.json", "校对字幕.srt"})
        self.write_ad(self.work, AD)
        self.assertEqual(len(self.export(self.work)[0]), 1)
        self.assertEqual({p.name for p in self.work.glob("*.srt")}, {"校对字幕.srt", "成稿.srt"})
        self.assertFalse(any(p.is_dir() for p in self.work.iterdir()))
        # 有内容才建的记录：建了就要核对
        (self.work / "特殊口述记录.csv").write_text("写错的表头\n", encoding="utf-8")
        code, _, err = self.run_main(export, "--project-dir", self.work, "--no-lrc", "--desktop-result", self.work / "成稿.srt")
        self.assertEqual(code, 1)
        self.assertIn("特殊口述记录", err)
        # 已有工程：全片新制不覆盖，修订另建
        self.assertEqual(start()[0], 1)
        old = self.dialogue("旧稿.srt", AD)
        revise = ("--project-mode", "revision", "--baseline-srt", old)
        self.assertEqual([Path(start(*revise)[1]["PROJECT"]).name for _ in range(2)], ["修订", "修订 2"])
        self.assertEqual(len(self.rows(self.work)), 1)

    def test_old_project_goes_on(self):
        """以前的工程放在“草稿”“交付”里，照原来的位置继续做。"""
        project, draft = self.work / "短片-口述影像", self.work / "短片-口述影像" / "草稿"
        (draft / "基线").mkdir(parents=True)
        (project / "交付").mkdir()
        write_srt(draft / "基线" / "核准对白字幕.srt", [Subtitle(*LINE)])
        (draft / "短片_画面口述.csv").write_text("开始时间,结束时间,口述文案\n00:00:01.000,00:00:03.000,小林进门。\n", encoding="utf-8-sig")
        (draft / "项目配置.json").write_text(json.dumps({"title": "短片", "program_end": "00:00:10.000", "export_basename": "短片_口述影像",
            "working_csv": "草稿/短片_画面口述.csv", "dialogue_srt": "草稿/基线/核准对白字幕.srt", "exception_audit": "草稿/同步与例外台账.csv",
            "default_candidate_output_dir": "草稿/候选导出"}, ensure_ascii=False), encoding="utf-8")
        for name in ("结果.srt", "成稿.srt"):
            result = self.work / name
            code, _, err = self.run_main(export, "--project-dir", project, "--no-lrc", "--desktop-result", result)
            self.assertEqual(code, 0, err)
            self.assertEqual(result.read_bytes(), (project / "交付" / "短片_口述影像.srt").read_bytes())
        self.assertEqual({p.name for p in project.iterdir()}, {"草稿", "交付"})
        self.assertTrue((draft / "历史备份").is_dir())

    def test_every_changed_old_line_is_listed(self):
        """大范围的“改写”不能盖住漏掉的旧口述。"""
        lines = [(1000, 1900, "阿雪推开门。"), (2400, 3100, "小陈放下杯子。"), (4000, 5000, "两人坐下。")]
        old = self.dialogue("旧稿.srt", *lines)
        new = (1000, 1900, "阿雪撞开门。")

        def run(mode, cues, *records):
            project = self.init("--project-mode", mode, "--baseline-srt", old, "--empty-working-csv")
            self.write_ad(project, *cues)
            with (project / "修订变更记录.csv").open("a", encoding="utf-8", newline="") as handle:
                for i, (kind, olds, news, ok) in enumerate(records, 1):
                    csv.writer(handle).writerow([f"CHG_{i:04d}", kind, "00:00:01.000", "00:00:03.100", olds, news,
                                                 "动作看错了", "修改要求第 1 条", ok, "通过"])
            code, _, err = self.run_main(export, "--project-dir", project, "--compact", "--no-lrc",
                                         "--desktop-result", self.work / "成稿.srt")
            shutil.rmtree(project)
            return code, err

        first, second = "00:00:01.000", "00:00:02.400"
        for mode in ("revision", "patch"):
            with self.subTest(mode=mode):
                code, err = run(mode, [new, lines[2]], ("改写", f"{first}--00:00:01.900", first, "不需要"))
                self.assertEqual(code, 1)
                self.assertIn("00:00:02.400“小陈放下杯子。”", err)
                self.assertNotIn("两人坐下", err)
                # 两条都写上，仍登记为改写：少了一条，要说清是合并还是删除
                code, err = run(mode, [new, lines[2]], ("改写", f"{first}、{second}", first, "不需要"))
                self.assertEqual(code, 1)
                self.assertIn("登记为合并", err)
                # 登记清楚的照常导出
                good = (
                    ([new, *lines[1:]], [("改写", first, first, "不需要")]),
                    ([new, *lines[1:]], [("改写", "00:00:01,000 --> 00:00:01,900", first, "不需要")]),
                    ([new, lines[2]], [("改写", first, first, "不需要"), ("删除", second, "不适用", "已批准")]),
                    ([(1000, 3100, "阿雪撞开门，小陈放下杯子。"), lines[2]], [("合并", f"{first}、{second}", first, "不需要")]),
                    ([(1000, 1400, "门开了。"), (1500, 1900, "阿雪进来。"), *lines[1:]],
                     [("拆分", first, f"{first}、00:00:01.500", "不需要")]),
                )
                for cues, records in good:
                    code, err = run(mode, cues, *records)
                    self.assertEqual(code, 0, err)

    def test_unmarked_revision_as_before(self):
        original = self.dialogue("原对白.srt", LINE)
        old = self.dialogue("旧稿.srt", AD, LINE)
        project = self.init("--source-language", "non-zh", "--dialogue-srt", original,
                            "--project-mode", "revision", "--baseline-srt", old)
        self.assertEqual([r[2] for r in self.rows(project)], [AD[2]])
        self.assertEqual([c.role for c in self.export(project)[0]], ["description", "subtitle"])

    def test_split_marked_script(self):
        old = self.root / "旧稿.srt"
        old.write_text(srt((*AD, D), (*LINE, S)), encoding="utf-8-sig", newline="")
        table, speech = self.root / "口述.csv", self.root / "译文.srt"
        code, out, err = self.run_main(srt_to_csv, old, "-o", table, "--dialogue-output", speech)
        self.assertEqual(code, 0, err)
        self.assertNotIn(LINE[2][:5], table.read_text(encoding="utf-8-sig"))
        self.assertEqual(load_srt(speech), [Subtitle(*LINE)])
        self.assertNotIn("\t", speech.read_text(encoding="utf-8-sig"))
        self.assertEqual(self.run_main(srt_to_csv, old, "-o", self.root / "另.csv", "--dialogue-output", old, "--overwrite")[0], 1)
        self.assertIn(S, old.read_text(encoding="utf-8-sig"))


if __name__ == "__main__":
    unittest.main()
