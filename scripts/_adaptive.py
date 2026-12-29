"""Local scene and motion sampling for contact sheets. No model or network calls."""
from __future__ import annotations

import json
import math
import re
import subprocess
import sys
from pathlib import Path

from _common import ms_to_timecode, sha256, work_dir
from _evidence import cache_key, manifest, remember, reuse

# Downscale before crossing the process boundary. Scan every decoded frame, including
# one-frame inserts. Compare luminance in 8x6 blocks and track changes of colour too.
WIDTH, HEIGHT = 64, 36
LUMA = WIDTH * HEIGHT
FRAME_SIZE = LUMA * 3 // 2  # planar YUV 4:2:0
OVERVIEW_MIN_MS = 1000
MAX_MS = {"overview": 180_000, "full": 120_000}
TIMES = re.compile(rb"\bn:\s*\d+\s+pts:\s*-?\d+\s+pts_time:\s*([0-9.eE+-]+)")


def run(cmd: list[str]) -> tuple[bytes, list[int]]:
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr[-900:].decode("utf-8", errors="replace"))
    return result.stdout, [round(float(t) * 1000) for t in TIMES.findall(result.stderr)]


def changes(frame: bytes, other: bytes) -> tuple[float, float, float]:
    if frame == other:
        return 0, 0, 0
    blocks = [0] * 48
    # Each block spans 8 pixels horizontally and 6 lines vertically.
    for y in range(HEIGHT):
        row = y * WIDTH
        base = (y // 6) * 8
        for x in range(0, WIDTH, 8):
            i = row + x
            blocks[base + x // 8] += sum(abs(a - b) for a, b in zip(frame[i:i+8], other[i:i+8]))
    chroma = sum(abs(a - b) for a, b in zip(frame[LUMA:], other[LUMA:])) / (FRAME_SIZE - LUMA)
    return sum(blocks) / LUMA, max(blocks) / 48, chroma


def smooth_middle(previous: bytes, frame: bytes, following: bytes) -> bool:
    """Skip a local burst only when it continues smoothly in the same direction."""
    avg, peak, color = changes(frame, following)
    if not (0.45 <= avg < 13 and peak >= 46 and color < 8):
        return False
    # A briefly visible object or a reversal can be lost even between similar frames.
    # Check local extremes, and require actual motion across both intervals.
    reversals = 0
    for left, mid, right in zip(previous, frame, following):
        if mid < min(left, right)-16 or mid > max(left, right)+16:
            reversals += 1
            if reversals > 12 or abs(mid-left) > 80:
                return False
    return True


def choose(raw: bytes, pts: list[int]) -> tuple[list[int], list[int]]:
    """Use elapsed time, not frame numbers, so variable frame rates are supported."""
    if not pts or len(raw) != len(pts) * FRAME_SIZE:
        raise ValueError("无画面或本地帧时间戳数量不匹配，请核对区间或改用固定帧率")
    selected, cuts = [0], []
    last = previous = raw[:FRAME_SIZE]
    for i in range(1, len(pts)):
        if pts[i] < pts[i-1]:
            raise ValueError("视频时间戳倒退，请检查原片")
        frame = raw[i*FRAME_SIZE:(i+1)*FRAME_SIZE]
        gap = pts[i] - pts[selected[-1]]
        avg, peak, color = changes(frame, previous)
        cut = avg >= 27 or color >= 17
        abrupt = peak >= 46 and avg >= 0.45
        if cut:
            cuts.append(i)
        if (abrupt and not cut and avg < 13 and color < 8 and 125 <= gap < 500
                and selected[-1] == i-1 and i-1 not in cuts and i+1 < len(pts)
                and pts[i+1] - pts[i-1] <= 500
                and smooth_middle(previous, frame, raw[(i+1)*FRAME_SIZE:(i+2)*FRAME_SIZE])):
            keep = False
        elif cut or (abrupt and gap >= 125):
            keep = True
        elif gap < 125:
            keep = False
        else:
            drift, local, tint = changes(frame, last)
            # Fast motion, expressive gestures, ordinary movement, slow drift, near-static.
            if avg >= 13 or color >= 8:
                interval = 125
            elif avg >= 8 or peak >= 35:
                interval = 250
            elif drift >= 6 or local >= 19 or tint >= 5:
                interval = 500
            elif drift >= 1.6 or local >= 6 or tint >= 2:
                interval = 1200
            else:
                interval = 3500
            keep = gap >= interval
        if keep:
            selected.append(i)
            last = frame
        previous = frame
    # Retain the tail as context, even if it is visually similar.
    if pts[-1] - pts[selected[-1]] >= 500:
        selected.append(len(pts)-1)
    return selected, cuts


def choose_overview(raw: bytes, pts: list[int]) -> tuple[list[int], list[int]]:
    """Sparse pass for a first look. Sources near 2 fps differ on almost every frame, so
    the full rules would keep nearly all of them. Shots under a second may be missed."""
    if not pts or len(raw) != len(pts) * FRAME_SIZE:
        raise ValueError("无画面或本地帧时间戳数量不匹配，请核对区间或改用固定帧率")
    selected, cuts, pending = [0], [], False
    last = previous = raw[:FRAME_SIZE]
    for i in range(1, len(pts)):
        if pts[i] < pts[i-1]:
            raise ValueError("视频时间戳倒退，请检查原片")
        frame = raw[i*FRAME_SIZE:(i+1)*FRAME_SIZE]
        avg, _, color = changes(frame, previous)
        if avg >= 27 or color >= 17:
            cuts.append(i)
            pending = True
        gap = pts[i] - pts[selected[-1]]
        if gap >= OVERVIEW_MIN_MS:
            drift, local, tint = changes(frame, last)
            if pending:
                interval = OVERVIEW_MIN_MS
            elif drift >= 13 or tint >= 8:
                interval = 1500
            elif drift >= 6 or local >= 19 or tint >= 5:
                interval = 2500
            elif drift >= 1.6 or local >= 6 or tint >= 2:
                interval = 4000
            else:
                interval = 6000
            if gap >= interval:
                selected.append(i)
                last, pending = frame, False
        previous = frame
    if pts[-1] - pts[selected[-1]] >= OVERVIEW_MIN_MS:
        selected.append(len(pts)-1)
    return selected, cuts


def selection_expression(indices: list[int]) -> str:
    """Compress runs, then keep the parser depth logarithmic on sparse frames."""
    if not indices:
        raise ValueError("没有可用的画面")
    terms = []
    start = end = indices[0]
    for i in indices[1:]:
        if i == end + 1:
            end = i
            continue
        terms.append(f"eq(n,{start})" if start == end else f"between(n,{start},{end})")
        start = end = i
    terms.append(f"eq(n,{start})" if start == end else f"between(n,{start},{end})")
    while len(terms) > 1:
        terms = [f"({terms[i]}+{terms[i+1]})" if i+1 < len(terms) else terms[i]
                 for i in range(0, len(terms), 2)]
    return terms[0]


def render_pages(base, selected, times, folder, suffix, width, quality, drawtext, cols, rows):
    per_page = cols * rows

    def batch(offset, size, via_file):
        indices = selected[offset:offset + size]
        prefix = f"batch-{offset}-" if not via_file else "all-"
        overlay = drawtext.replace("drawtext=", f"drawtext=start_number={offset}:", 1)
        graph = ",".join([f"select='{selection_expression(indices)}'", "showinfo",
                          f"scale={width}:-2", overlay, f"tile={cols}x{rows}"])
        cmd = list(base)
        if via_file:
            script = folder / "filters.txt"
            script.write_text(graph, encoding="utf-8")
            cmd += ["-/filter:v", str(script)]
        else:
            cmd += ["-vf", graph]
        cmd += ["-fps_mode", "passthrough"]
        if suffix.lower() != ".png":
            cmd += ["-q:v", str(quality)]
        _, actual = run(cmd + [str(folder / (prefix + "%04d" + suffix))])
        images = sorted(folder.glob(prefix + "*" + suffix))
        if (actual != times[offset:offset+size] or len(images) != math.ceil(len(indices)/per_page)
                or not all(p.stat().st_size for p in images)):
            raise ValueError("拼图回查发现时间或页数异常")
        return images

    # Short filters also work on older builds. Isolate a failed first attempt.
    if len(selected) <= 64:
        return batch(0, len(selected), False)
    try:
        return batch(0, len(selected), True)
    except ValueError as error:
        print(f"warning: 整段拼图失败，按整页分批重试：{str(error)[-180:]}", file=sys.stderr)
        step = max(1, 64 // per_page) * per_page
        return [path for offset in range(0, len(selected), step)
                for path in batch(offset, step, False)]


def previous_pages(output: Path) -> dict[Path, str]:
    """Only accept the exact numbered sequence owned by a prior adaptive run."""
    try:
        record = json.loads(manifest(output).read_text(encoding="utf-8"))
        files = record["files"]
        if (not record["key"]["options"]["mode"].startswith("adaptive-")
                or not isinstance(files, dict) or output.name not in files):
            return {}
        pages = [output.with_name(f"{output.stem}-{i:03}{output.suffix}")
                 for i in range(2, len(files)+1)]
        return {p: files[p.name] for p in pages}
    except (OSError, KeyError, AttributeError, ValueError, TypeError):
        return {}


def remove_obsolete_pages(old: dict[Path, str], files: list[Path]) -> None:
    for page in old.keys() - set(files):
        try:
            if page.is_file() and not page.is_symlink() and sha256(page) == old[page]:
                page.unlink()
        except OSError as error:
            print(f"warning: 旧分页未清理：{error}", file=sys.stderr)


def thin_motion(raw, pts, chosen, cuts):
    """Drop only redundant intermediate samples on short smooth motion runs."""
    protected = {j for i in cuts for j in (i-1, i, i+1)}
    kept = [chosen[0]]
    for i, right in zip(chosen[1:-1], chosen[2:]):
        left = kept[-1]
        if i not in protected and pts[right] - pts[left] <= 500:
            # Preserve local peaks, direction reversals and flashes. Smooth
            # intermediates should lie between neighbours on most pixels.
            frames = [raw[k*FRAME_SIZE:(k+1)*FRAME_SIZE] for k in (left, i, right)]
            avg, peak, color = changes(frames[1], frames[0])
            # On sparse captures two adjacent observations can be almost identical.
            after = changes(frames[1], frames[2])
            if any(y < 3 and block < 30 and uv < 2 for y, block, uv in [(avg, peak, color), after]):
                continue
            if avg < 6 and peak < 45 and color < 4:
                violations = sum(b < min(a,c)-14 or b > max(a,c)+14
                                 for a,b,c in zip(*frames))
                if violations <= 12:
                    continue
        kept.append(i)
    if len(chosen) > 1:
        kept.append(chosen[-1])
    return kept


def extract(ffmpeg: str, media: Path, start: int, end: int, output: Path, width: int,
            columns: int, quality: int, limit: int, drawtext: str, refresh: bool, thin: bool = False,
            density: str = "overview") -> None:
    if end - start > MAX_MS[density]:
        raise ValueError(f"自适应分析每次最多 {MAX_MS[density] // 1000} 秒，请按时间连续分段")
    if output.suffix.lower() not in (".jpg", ".jpeg", ".png") or output.resolve() == media:
        raise ValueError("请指定独立的 .jpg、.jpeg 或 .png 联系表路径")
    if columns > 7 or limit < columns:
        raise ValueError("自适应拼图须为 1–7 列，--max-frames 至少容纳一行")
    options = dict(start=start, end=end, width=width, columns=columns,
                   quality=quality, limit=limit, overlay=drawtext, thin=thin,
                   mode="adaptive-v5" if density == "full" else "adaptive-overview-v1")
    key = cache_key(media, ffmpeg, options)
    record = None if refresh else reuse(output, key)
    cached = record is not None
    if not cached:
        base = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info",
                "-ss", ms_to_timecode(start), "-t", ms_to_timecode(end-start),
                "-i", str(media), "-map", "0:v:0", "-an", "-sn", "-dn"]
        raw, pts = run(base + ["-vf", f"scale={WIDTH}:{HEIGHT}:flags=area,format=yuv420p,showinfo",
                               "-fps_mode", "passthrough", "-f", "rawvideo", "-"])
        # Input seeks can round to the next timebase tick. Keep [start, end) only.
        if pts and pts[-1] >= end - start:
            from bisect import bisect_left
            pts = pts[:bisect_left(pts, end - start)]
            raw = raw[:len(pts)*FRAME_SIZE]
        selected, cuts = (choose if density == "full" else choose_overview)(raw, pts)
        before_thinning = len(selected)
        if thin:
            selected = thin_motion(raw, pts, selected, cuts)
        times = [pts[i] for i in selected]
        del raw
        if pts[0] < 0:
            raise ValueError("画面时间早于请求起点，请检查原片时间轴")
        if len(selected) > 1400:
            raise ValueError("密集切换过多，请缩短当前区间，不截断画面")
        # Evenly sized pages avoid a mostly empty tail. Keep the maximum grid at six rows.
        cols = min(len(selected), columns)
        capacity = cols * min(6, limit // cols)
        pages = math.ceil(len(selected) / capacity)
        rows = math.ceil(len(selected) / (cols * pages))
        old = previous_pages(output)
        output.parent.mkdir(parents=True, exist_ok=True)
        with work_dir(output.parent) as tmp:
            images = render_pages(base, selected, times, Path(tmp), output.suffix, width,
                                  quality, drawtext, cols, rows)
            if key != cache_key(media, ffmpeg, options):
                raise ValueError("处理期间原片发生变化，请重新核对")
            files = [output] + [output.with_name(f"{output.stem}-{i:03}{output.suffix}")
                                for i in range(2, pages+1)]
            for image, dest in zip(images, files):
                image.replace(dest)
        details = dict(frames=len(pts), original_count=before_thinning, selected_ms=[start+t for t in times],
                       cuts_ms=[start+pts[i] for i in cuts], columns=cols, rows=rows)
        record = remember(output, key, files, details)
        remove_obsolete_pages(old, files)
    info = record["details"]
    files = [output.with_name(name) for name in record["files"]]
    print(f"CONTACT_SHEET={output}")
    print(f"RANGE={ms_to_timecode(start)} --> {ms_to_timecode(end)}")
    print(f"CACHE={'HIT' if cached else 'MISS'} FPS=adaptive DENSITY={density} SCANNED={info['frames']} "
          f"SELECTED={len(info['selected_ms'])} CUT_HINTS={len(info['cuts_ms'])}")
    print(f"PAGES={len(files)} GRID={info['columns']}x{info['rows']} TILE_WIDTH={width} "
          f"SIZE_KB={sum(p.stat().st_size for p in files)/1024:.1f}")
    print(f"SELECTED_FPS={1000*len(info['selected_ms'])/(end-start):.2f} "
          f"THINNED={info['original_count']-len(info['selected_ms'])}")
    if len(files) > 1:
        print(f"MORE_PAGES={files[1].name} ... {files[-1].name}")
    for left, right in zip([start, *info["selected_ms"]], [*info["selected_ms"], end]):
        if right - left > (4000 if density == "full" else 6500):
            print(f"CHECK_RANGE={ms_to_timecode(left)}--{ms_to_timecode(right)}")
    print(f"MANIFEST={manifest(output)}")
