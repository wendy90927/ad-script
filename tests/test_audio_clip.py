from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "analyze_audio.py"


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "没有 ffmpeg")
class AudioClipTests(unittest.TestCase):
    """音频文件名里只能装声音，编码要和扩展名一致，漏写 --audio-only 也一样；否则 AI 服务器当成坏文件拒收。"""

    def streams(self, path: Path) -> list[str]:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, check=True).stdout
        return out.split()

    def test_suffix_decides_the_content(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            film = Path(td) / "film.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:d=3", "-f", "lavfi", "-i", "sine=d=3",
                            "-c:v", "libx264", "-c:a", "aac", "-shortest", str(film)], check=True)
            for suffix, codecs in ((".wav", ["pcm_s16le"]), (".m4a", ["aac"]), (".mp3", ["mp3"]), (".flac", ["flac"]), (".ogg", ["opus"]),
                                   (".mp4", ["h264", "aac"])):
                for extra in ([], ["--audio-only"]) if suffix != ".mp4" else ([],):
                    with self.subTest(suffix=suffix, extra=extra):
                        out = Path(td) / f"clip{len(extra)}{suffix}"
                        r = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPT), "clip", str(film), "--start", "00:00:00.500",
                                            "--end", "00:00:02.500", "-o", str(out), *extra], capture_output=True, text=True, encoding="utf-8")
                        self.assertEqual(r.returncode, 0, r.stderr)
                        self.assertEqual(self.streams(out), codecs)


if __name__ == "__main__":
    unittest.main()
