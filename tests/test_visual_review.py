"""Local video, candidate selection and evidence boundaries for visual rechecking."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from review_events import choose_windows, motion_peak, review, sample_indices
from _adaptive import FRAME_SIZE
from _common import Subtitle


class VisualReviewTests(unittest.TestCase):
    def test_visual_onset_without_any_text(self):
        blank = bytes(FRAME_SIZE)
        flash = bytearray(blank)
        for i in range(6):
            flash[i*64:i*64+8] = bytes([155])*8
        pts = [0, 250, 500, 750]
        peak = motion_peak(blank*2 + flash + blank, pts)
        self.assertEqual(peak, 500)
        self.assertEqual(choose_windows([], 0, 1000, peak), ([(0, 1000)], []))
        self.assertIsNone(motion_peak(blank*4, pts))

    def test_window_limits_and_cue_context(self):
        entries = [Subtitle(800, 1900, "阿远偷笑。"), Subtitle(2000, 3100, "阿远按下电钮。"),
                   Subtitle(6300, 7100, "阿远挣脱了。"), Subtitle(9800, 10100, "他抡起棍子。")]
        shown, deferred = choose_windows(entries, 1950, 11000, 2150)
        self.assertEqual(len(shown), 2)
        self.assertEqual(len(deferred), 1)
        self.assertTrue(any(a <= 2000 < b for a, b in shown))
        for a, b in shown+deferred:
            self.assertTrue(1950 <= a < b <= 11000 and b-a <= 3000)
        self.assertEqual(choose_windows(entries, 14000, 16000, None), ([], []))

    def test_no_synthetic_frames(self):
        for n in (1, 7, 12, 13, 59):
            self.assertEqual(sample_indices(n, True), list(range(n)))
            subset = sample_indices(n, False)
            self.assertEqual(len(set(subset)), min(n, 12))
            self.assertEqual((subset[0], subset[-1]), (0, n-1))
        with self.assertRaises(ValueError):
            sample_indices(0, True)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_full_rate_and_cache(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            draft = root/"草稿"
            draft.mkdir()
            media = root/"反查 样片.mp4"
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi",
                            "-i", "testsrc2=s=320x180:r=25:d=2", "-c:v", "libx264",
                            "-preset", "ultrafast", str(media)], check=True)
            csv = draft/"稿.csv"
            csv.write_text("开始时间,结束时间,口述文案\n00:00:00.100,00:00:01.100,小林一笑，伸手按下开关。\n",
                           encoding="utf-8-sig")
            config = dict(source_media=str(media), program_end="00:00:02.000", working_csv="草稿/稿.csv")
            (draft/"项目配置.json").write_text(json.dumps(config), encoding="utf-8-sig")
            def run(exact):
                with redirect_stdout(StringIO()) as out:
                    review(root, 0, 1000, exact)
                return out.getvalue()
            self.assertIn("SHOWN=12/25", run(False))
            self.assertNotIn("小林", run(False))
            csv.unlink()
            self.assertIn("SHOWN=25/25 PAGES=4 CACHE=MISS", run(True))
            report = run(True)
            self.assertIn("CACHE=HIT", report)
            files = [Path(line.split("=", 1)[1]) for line in report.splitlines() if line.startswith("REVIEW_IMAGE=")]
            self.assertEqual(len(files), 4)
            self.assertTrue(files[0].name.startswith("逐帧_000000_000001"))
            files[-1].write_bytes(b"broken")
            self.assertIn("CACHE=MISS", run(True))
            self.assertGreater(files[-1].stat().st_size, 6)
            with self.assertRaises(ValueError):
                review(root, 0, 2300, True)
            with self.assertRaises(ValueError):
                review(root, 0, 3800, True)
