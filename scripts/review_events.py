"""Second look at short visual events, without displaying the draft or its notes."""
from __future__ import annotations

import argparse
from bisect import bisect_left
import math
from pathlib import Path
import re
import shutil
import sys

from _adaptive import FRAME_SIZE, WIDTH, HEIGHT, changes, render_pages, run
from _common import Layout, load_project_config, load_working_csv, ms_to_timecode as tc, resolve_project_path, timecode_to_ms, work_dir
from _evidence import cache_key, remember, reuse
from extract_contact_sheet import detect_fontfile

# Locate risks, never infer the actor, feeling, or actual action from these words.
REACTION = re.compile(r"笑|愣|怔|一惊|瞪|眯眼|皱眉|变脸|眼珠|停住|探出头|探头")
USE = re.compile(r"伸手|伸爪|伸长|蘸|抄起|抓起|拿起|拾起|捡起|掏出|按下|举起|搬来|抽出|拉开|摸出")
CONTACT = re.compile(r"猛地一松|弹进|一拳|挥拳|抡起|打中|打进|砸中|猛踹|猛击|扑空|蹬着|攥住|扣住|猛拉|扯住|戳|勾住|挂住")
ESCAPE = re.compile(r"翻过|翻身|脱身|逃脱|溜了|挣脱|险些|脱险|弹开|飞出去|甩开|蹿了出来")
SHIFT = re.compile(r"拐进|拐过|绕过|转过墙角|急刹|刹住|滑出老远|掉头")
AFTER = re.compile(r"捂着|捂住|惨叫|跳开|跺脚|摔倒|后仰|跌倒|栽倒|倒地|弹回")


def cue_risks(entries):
    """Yield review times on the working media clock, including cross-cue links."""
    for i, cue in enumerate(entries):
        prev = entries[i-1] if i and cue.start_ms-entries[i-1].end_ms <= 2200 else None
        before = prev.text if prev else ""
        text = cue.text
        if USE.search(text) and (REACTION.search(before + text) or "蘸" in text):
            yield cue.start_ms, 6, "视线、所见物与表情先后"
        elif CONTACT.search(text) or ESCAPE.search(text):
            yield (cue.start_ms+cue.end_ms)//2, 5, "接触部位、脱险或受力过程"
        elif prev and AFTER.search(text) and not CONTACT.search(before):
            yield prev.end_ms-350, 4, "结果前的实际动作"
        elif prev and SHIFT.search(before) and REACTION.search(text):
            yield cue.start_ms, 3, "方向和前后位置变化"


def motion_peak(raw, pts):
    """Find an onset after relative stillness. No script, notes or cut list required."""
    if len(raw) != len(pts)*FRAME_SIZE:
        raise ValueError("画面与时间戳数量不一致")
    best = None
    last = 0.0
    for i in range(1, len(pts)):
        pos = i*FRAME_SIZE
        avg, peak, color = changes(raw[pos-FRAME_SIZE:pos], raw[pos:pos+FRAME_SIZE])
        # Ignore obvious shot changes, favour a sudden local change over a long pan.
        if i >= 2 and peak >= 22 and avg < 27 and color < 17:
            score = peak - last - avg
            if score >= 18 and (best is None or score > best[0]):
                best = (score, pts[i])
        last = peak
    return best[1] if best else None


def choose_windows(entries, start, end, peak):
    """Group nearby leads, show at most two sheets and report every deferred lead."""
    leads = [(t, priority, label) for t, priority, label in cue_risks(entries) if start <= t < end]
    if peak is not None and start <= peak < end:
        leads.append((peak, 2, "局部突变"))
    windows = []
    for center, _, _ in sorted(leads, key=lambda item: -item[1]):
        left = max(start, min(center-1500, end-3000))
        right = min(end, left+3000)
        if not any(a <= center < b for a, b in windows):
            windows.append((left, right))
    return sorted(windows[:2]), sorted(windows[2:])


def scan(ffmpeg, media, start, end):
    base = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info", "-ss", tc(start),
            "-t", tc(end-start), "-i", str(media), "-map", "0:v:0", "-an", "-sn", "-dn"]
    raw, times = run(base + ["-vf", f"scale={WIDTH}:{HEIGHT}:flags=area,format=yuv420p,showinfo",
                             "-fps_mode", "passthrough", "-f", "rawvideo", "-"])
    if (not times or times[0] < 0 or any(b < a for a, b in zip(times, times[1:]))
            or len(raw) != len(times)*FRAME_SIZE):
        raise ValueError("请检查局部媒体、时间戳及范围")
    n = bisect_left(times, end-start)
    return base, raw[:n*FRAME_SIZE], times[:n]


def sample_indices(n, exact):
    if not n:
        raise ValueError("反查区间没有视频帧")
    if exact or n <= 12:
        return list(range(n))
    return [round(i*(n-1)/11) for i in range(12)]


def name_time(ms):
    """文件名里的时间：001704；不是整秒的带毫秒，写成 001704-200。"""
    return tc(ms).replace(":", "").replace(".000", "").replace(".", "-")


def review(root, start, end, exact=False):
    max_ms = 3000 if exact else 60000
    if not 0 <= start < end or end-start > max_ms:
        raise ValueError(f"本模式一次需在 0 到 {max_ms//1000} 秒内，请按事件拆分")
    config = load_project_config(Layout(root).config)
    if config.get("program_end") and end > timecode_to_ms(config["program_end"]):
        raise ValueError("反查超过工程终点")
    media = resolve_project_path(root, config.get("source_media"))
    ffmpeg = shutil.which("ffmpeg")
    if not media or not media.is_file() or not ffmpeg:
        raise ValueError("请核对工程素材路径和 FFmpeg")
    media = media.resolve(strict=True)
    width, cols = (768, 2) if exact else (480, 3)
    opts = dict(mode="review-v1", start=start, end=end, exact=exact, width=width, cols=cols)
    key = cache_key(media, ffmpeg, opts)
    if exact:
        windows, other = [(start, end)], []
    else:
        work = resolve_project_path(root, config.get("working_csv"))
        if not work:
            raise ValueError("未指定工程工作表")
        entries, errors = load_working_csv(work)
        if errors:
            raise ValueError(errors[0])
        entries.sort(key=lambda e: e.start_ms)
        _, raw, pts = scan(ffmpeg, media, start, end)
        if not pts:
            raise ValueError("本段没有可供核查的视频帧")
        local = motion_peak(raw, pts)
        del raw
        windows, other = choose_windows(entries, start, end, start+local if local is not None else None)
    folder = Layout(root).reviews
    if not folder.resolve().is_relative_to(root.resolve()):
        raise ValueError("反查目录越出工程")
    font = detect_fontfile()
    font_arg = f"fontfile='{font}':" if font else ""
    print(f"REVIEW_WINDOWS={len(windows)} 先看原图，独立判断前后变化，再核稿。")
    for left, right in windows:
        folder.mkdir(parents=True, exist_ok=True)
        output = folder/f"{'逐帧' if exact else '复核'}_{name_time(left)}_{name_time(right)}.jpg"
        page_key = cache_key(media, ffmpeg, dict(opts, start=left, end=right, font=font))
        record = reuse(output, page_key)
        hit = record is not None
        if not hit:
            base, _, times = scan(ffmpeg, media, left, right)
            selected = sample_indices(len(times), exact)
            overlay = (f"drawtext={font_arg}text='%{{pts\\:hms\\:{left/1000:.3f}}}':"
                       "x=6:y=6:fontsize=18:fontcolor=white:box=1:boxcolor=black@0.65")
            rows = min(4, math.ceil(len(selected)/cols))
            with work_dir(folder) as tmp:
                images = render_pages(base, selected, [times[i] for i in selected],
                                      Path(tmp), ".jpg", width, 4, overlay, cols, rows)
                if key != cache_key(media, ffmpeg, opts):
                    raise ValueError("源文件已变化，请按当前素材重新核查")
                files = [output] + [output.with_name(f"{output.stem}-{i:03}.jpg")
                                    for i in range(2, len(images)+1)]
                if any(p.resolve() == media or p.is_symlink() for p in files):
                    raise ValueError("反查输出与素材冲突")
                for image, path in zip(images, files):
                    image.replace(path)
            record = remember(output, page_key, files, dict(frames=len(times), shown=len(selected)))
        details = record["details"]
        print(f"RANGE={tc(left)}--{tc(right)} SHOWN={details['shown']}/{details['frames']} "
              f"PAGES={len(record['files'])} CACHE={'HIT' if hit else 'MISS'}")
        for name in record["files"]:
            print(f"REVIEW_IMAGE={folder/name}")
    for a, b in other:
        print(f"ALSO_CHECK={tc(a)}--{tc(b)}")
    if not windows:
        print("未检出候选。仍须按画面反查重要转折，可用 --exact 指定短段。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", type=Path, required=True)
    parser.add_argument("--start", type=timecode_to_ms, required=True)
    parser.add_argument("--end", type=timecode_to_ms, required=True)
    parser.add_argument("--exact", action="store_true", help="只读素材，指定不超过 3 秒，分页展示全部原有帧")
    args = parser.parse_args()
    try:
        review(args.project_dir.resolve(), args.start, args.end, args.exact)
    except (OSError, ValueError) as err:
        print(f"error: {err}", file=sys.stderr)
        sys.exit(1)
