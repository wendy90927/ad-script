"""Run from the skill root with python -B -m unittest discover -s tests."""
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import _adaptive as adaptive
from _common import Subtitle, timing_risks, work_dir
from _evidence import remember
from validate_and_export import garbled_errors, match_continuation, restore_prefix_times, validate_export_track


class SamplingTests(unittest.TestCase):
    def test_motion_and_flash(self):
        def frame(value):
            y = bytearray(adaptive.FRAME_SIZE)
            for row in range(6):
                y[row*64:row*64+8] = bytes([value])*8
            return bytes(y)

        pts = [0, 250, 500]
        smooth = b"".join(frame(x) for x in (0, 60, 120))
        flash = b"".join(frame(x) for x in (0, 60, 0))
        self.assertEqual(adaptive.choose(smooth, pts)[0], [0, 2])
        self.assertEqual(adaptive.choose(flash, pts)[0], [0, 1, 2])
        bright = bytes([200])*adaptive.FRAME_SIZE
        self.assertEqual(adaptive.choose(frame(0)+bright+frame(0), [0, 40, 80])[1], [1, 2])

    def test_overview_keeps_cuts_but_not_every_frame(self):
        def frame(value):
            return bytes([value])*adaptive.FRAME_SIZE

        # 每秒 2 帧、一直在变的素材：细看几乎全留，通看两帧至少隔 1 秒
        busy = b"".join(frame(20 + 15*(i % 2)) for i in range(21))
        pts = [i*500 for i in range(21)]
        chosen = adaptive.choose_overview(busy, pts)[0]
        self.assertLess(len(chosen), len(adaptive.choose(busy, pts)[0]))
        self.assertTrue(all(pts[b]-pts[a] >= adaptive.OVERVIEW_MIN_MS for a, b in zip(chosen, chosen[1:])))
        # 静止画面最多隔 6 秒；换镜头后的新画面一定留一帧
        still = frame(50)*9 + frame(150)*9
        pts = [i*1000 for i in range(18)]
        chosen, cuts = adaptive.choose_overview(still, pts)
        self.assertEqual((chosen, cuts), ([0, 6, 9, 15, 17], [9]))
        # 刚留过一帧就换镜头，等满 1 秒补上新镜头
        near = frame(50) + frame(150)*3
        self.assertEqual(adaptive.choose_overview(near, [0, 500, 1000, 1500])[0], [0, 2])

    def test_runs(self):
        self.assertEqual(adaptive.selection_expression([0, 1, 2, 5]), "(between(n,0,2)+eq(n,5))")

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_sparse_and_fallback(self):
        base = [shutil.which("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "info",
                "-f", "lavfi", "-i", "color=black:s=64x36:r=25:d=112"]
        original = adaptive.run
        calls = []

        def execute(cmd):
            calls.append(cmd)
            if fallback and "-/filter:v" in cmd:
                raise ValueError("simulated unsupported filter file")
            return original(cmd)

        for n, fallback in [(101, False), (1400, False), (195, True)]:
            with self.subTest(n=n), tempfile.TemporaryDirectory() as temp, patch.object(adaptive, "run", execute):
                calls.clear()
                indices = list(range(0, n*2, 2))
                pages = adaptive.render_pages(base, indices, [i*40 for i in indices],
                                              Path(temp), ".jpg", 220, 7, "drawtext=text=test", 4, 4)
                self.assertEqual(len(pages), (n+15)//16)
                if fallback:
                    self.assertGreater(len(calls), 1)

    def test_expired_pages(self):
        with tempfile.TemporaryDirectory() as temp:
            first = Path(temp)/"sheet.jpg"
            obsolete, edited, other = [Path(temp)/f"sheet-{i:03}.jpg" for i in (2, 3, 9)]
            for file in (first, obsolete, edited, other):
                file.write_bytes(b"original")
            remember(first, {"options": {"mode": "adaptive-v2"}}, [first, obsolete, edited], {})
            edited.write_bytes(b"external edit")
            adaptive.remove_obsolete_pages(adaptive.previous_pages(first), [first])
            self.assertFalse(obsolete.exists())
            self.assertEqual(edited.read_bytes(), b"external edit")
            self.assertTrue(first.exists() and other.exists())


class TimingTests(unittest.TestCase):
    def test_continuation(self):
        before = Subtitle(100, 1100, "开始。")
        manual = Subtitle(3000, 4000, "手工。")
        previous = [before, manual]
        for delta in (-21, -20, -1, 0, 1, 20, 21):
            new = [Subtitle(100+delta, 1100-delta, before.text), Subtitle(2000, 2400, "新增。"), manual]
            restored, errors = match_continuation(previous, new, 2000)
            self.assertEqual(bool(errors), abs(delta) > 20)
            if not errors:
                normalized = restore_prefix_times([], new, None, restored)[1]
                self.assertEqual(normalized[0], before)
                self.assertEqual(normalized[-1], manual)
        for new in ([before], [Subtitle(100, 1100, "改字。"), manual],
                    [before, Subtitle(3021, 4000, manual.text)],
                    [before, Subtitle(1200, 1600, "提前新增。"), manual]):
            self.assertTrue(match_continuation(previous, new, 2000)[1])

    def test_manual_times_and_new_cues(self):
        old = [Subtitle(2000, 2300, "手写。"), Subtitle(4000, 4500, "手写。")]
        added = Subtitle(2500, 3200, "新增。")
        for delta in (-21, -20, -1, 0, 1, 20, 21):
            track = [Subtitle(2000+delta, 2300-delta, old[0].text), added,
                     Subtitle(4000-delta, 4500+delta, old[1].text)]
            restored, errors = match_continuation(old, track, 2000)
            self.assertEqual(bool(errors), abs(delta) > 20)
            if not errors:
                normalized = restore_prefix_times([], track, None, restored)[1]
                self.assertEqual(normalized, [old[0], added, old[1]])
        for track in ([old[0], Subtitle(4000, 4500, "换字。")],
                      [old[0], Subtitle(3999, 4500, old[1].text), old[1]],
                      [old[0], Subtitle(4000, 4521, old[1].text)],
                      [Subtitle(1999, 2000, "提前新增。"), *old]):
            self.assertTrue(match_continuation(old, track, 2000)[1])
        shifted = [Subtitle(2010, 2290, old[0].text), Subtitle(2290, 3000, "冲突。"), old[1]]
        mapping, errors = match_continuation(old, shifted, 2000)
        self.assertFalse(errors)
        normalized = restore_prefix_times([], shifted, None, mapping)[1]
        self.assertTrue(validate_export_track(normalized, 5000))

    def test_garbled_text(self):
        def found(text, kept=()):
            return bool(garbled_errors([Subtitle(0, 1000, text)], set(kept)))

        for bad in ("?????", "??", "?? ???\n????", "??????-???", "他说????", "披肩\ufffd漂亮"):
            self.assertTrue(found(bad), bad)
            self.assertFalse(found(bad, [bad]), "现有稿子里原有的不拦")
        for good in ("披肩真漂亮", "什么？？？", "什么???", "?", "嘿 我认识你?", "Really??"):
            self.assertFalse(found(good), good)

    def test_restore_must_not_hide_overlap(self):
        old = [Subtitle(0, 1010, "开始。")]
        new = [Subtitle(0, 1000, "开始。"), Subtitle(1000, 2200, "接着。")]
        restored, errors = match_continuation(old, new, 1000)
        self.assertFalse(errors)
        normalized = restore_prefix_times([], new, None, restored)[1]
        self.assertTrue(validate_export_track(normalized, 3000))

    def test_risk_levels(self):
        cue = Subtitle(0, 1000, "你好。")
        for start, expected in [(3000, "仅超显示窗"), (2000, "仅超显示窗"),
                                (1999, "需复核"), (1500, "需复核"), (1499, "高风险")]:
            following = Subtitle(start, 5000, "对。")
            for track, dialogue in (([cue], [following]), ([cue, following], [])):
                self.assertEqual(timing_risks(track, dialogue, 5000, 1)[0].level, expected)
        self.assertEqual(timing_risks([cue], [], 1499, 1)[0].level, "高风险")


class WorkDirTests(unittest.TestCase):
    def test_inherits_access_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch("os.mkdir", wraps=os.mkdir) as made:
                with work_dir(Path(temp)) as staging:
                    (Path(staging)/"图.jpg").write_bytes(b"x")
                    self.assertEqual(Path(staging).parent, Path(temp))
            # 0o700 becomes an owner-only ACL on Windows and shuts out sandboxed runs.
            self.assertNotIn(0o700, [a for call in made.call_args_list for a in call.args])
            self.assertEqual(list(Path(temp).iterdir()), [])
            with self.assertRaises(ValueError), work_dir(Path(temp)):
                raise ValueError("stop")
            self.assertEqual(list(Path(temp).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
