"""Soft Chinese narration checks. The evidence still needs editorial review."""
from __future__ import annotations

from bisect import bisect_right
import re
from pathlib import Path

from _common import Layout, Entry, notes_section, timecode_to_ms, ms_to_timecode, was_watched
from review_events import cue_risks

# Look for a sequence of action-led cues, not merely the absence of a name.
# An object name in “瞪着某人” does not identify the actor.
LEADING_ACTION = re.compile(
    r"^(?:(?:突然|忽然|紧跟着|紧接着|接着|随即|猛地|赶紧|转身|又|再|还|一边)[，,]?\s*)*"
    r"(?:把|将|一松手|一抬|一转|双手|伸手|伸爪|抬腿|低头|抬头|回头|扭头|伸出|"
    r"瞪着|瞥|看向|望向|抱起|抱着|举起|举着|抓起|抓住|抡起|冲向|退后|"
    r"跳上|跑到|蹲下|趴下|扑向|扑过去|咧嘴|一笑|笑着|顺着|拍拍|露出|鼓起|挤出)"
)
FRAGMENT = re.compile(
    r"^(?:(?:紧跟着|紧接着|接着|随即|忽然|猛地|突然|又|再|退后一步|往前一步|转过身)[，,]?\s*)*"
    r"(?:(?:双手|两手|左手|右手)一松|松开(?:双手|手)|一松手|"
    r"(?:挨了|又挨了|又来)(?:一下|一脚|一拳|一巴掌)|"
    r"(?:手指|食指|两根手指|一只手|一只脚)(?:伸进|塞进|放进|探进)(?:嘴里|口中|口袋|洞里)|"
    r"(?:抬腿|抬脚|伸腿|抬手|伸手|转身)?(?:猛|使劲|用力|狠狠地?)(?:踹|踢|拉|推|砸|扯|拍|撞)(?:了一下)?)$"
)
PART = re.compile(r"^(?:[红黄黑白蓝灰绿粉棕紫]色?的?)?(?:拖鞋|皮鞋|靴子|高跟鞋|手套)(?:紧追|追|赶|扑|冲)")
MARK = re.compile(r"〔([^〔〕]+)〕")


def table(body, title):
    for line in notes_section(body, title).splitlines():
        if line.lstrip().startswith("|"):
            yield [s.strip() for s in line.strip().strip("|").split("|")]


def names_list(value):
    return [n.strip() for n in re.split(r"[,，、]", value or "") if n.strip()]


# AI 常在时间后面加说明，如“00:01:14.675（同事称老郑）”，只取时间；没有时间的（如“无”）不参与核对
HEARD_AT = re.compile(r"(\d{2,}:\d{2}:\d{2})(\.\d{3})?")


def heard_at(cell):
    found = HEARD_AT.search(cell)
    try:
        return timecode_to_ms(found[1] + (found[2] or ".000")) if found else None
    except ValueError:
        return None


SHOWN = re.compile(r"大字|字幕|写着|写有|标着|印着|刻着|显示|招牌|胸牌|名牌|证件|屏幕上|署名|落款|信封|念出")


def first_use_unheard(name, entries, dialogue, since=0):
    """The first cue using a name the audience has not heard: not spoken before, not read out from the picture."""
    if not re.search(r"[\u3400-\u9fff]{2}", name):
        return None
    first = next((e for e in entries if name in e.text), None)
    if first is None or first.start_ms < since:
        return None
    lead = first.text[:first.text.find(name)]
    if SHOWN.search(lead):
        return None
    spoken = {name, name[1:]} if len(name) == 3 else {name}
    if any(d.start_ms < first.start_ms and any(s in d.text for s in spoken) for d in dialogue or []):
        return None
    return first


def narrative_checks(entries: list[Entry], dialogue, notes: str = "", names: str = "", *, stats=None, since=0):
    """Return groups of (location, reason). Inputs are sorted, pure description cues.

    since limits the per-name checks, which report only the first hit, to cues from that time on."""
    actions, people, events = [], [], []
    groups = {"动作与指代": actions, "称谓与点名": people, "关键事件用词": events}
    roster = dict.fromkeys(names_list(names), 0)
    for cells in table(notes, "人物与称谓表"):
        if len(cells) < 5 or not cells[0] or cells[0] in {"核准称谓", "（待填写）", "---"}:
            continue
        name = cells[0]
        reveal = heard_at(cells[1])
        if reveal is None:
            continue
        roster[name] = reveal
        early = next((e for e in entries if since <= e.start_ms < reveal and name in e.text), None)
        if early:
            people.append((early.start_text, f"核对是否提前使用“{name}”"))
        else:
            # 填 00:00:00.000 的是前文已经点过名的人和系列角色，听众一开始就知道
            unheard = first_use_unheard(name, entries, dialogue, since) if reveal else None
            if unheard:
                people.append((unheard.start_text, f"听众还没听到“{name}”，核对名字从哪里来"))
        for alias in names_list(cells[4]):
            if alias == name or len(alias) < 2:
                continue
            hits = [e for e in entries if e.start_ms >= max(reveal, since) and alias in e.text and name not in e.text]
            if hits:
                people.append((hits[0].start_text, f"“{name}”另称“{alias}”共 {len(hits)} 条，核对是否需要衔接"))

    # Match overlap with [start, end), including a cue spanning the left boundary.
    # Prefix maxima allow a binary search even when a draft has overlaps.
    ends, latest = [], -1
    for e in entries:
        latest = max(latest, e.end_ms)
        ends.append(latest)
    evidence = []
    checked_ranges = 0
    for row in table(notes, "覆盖与关键事件"):
        if len(row) < 4 or not was_watched(row[1]):
            continue
        if len(row) >= 7:
            for stamp in re.findall(r"反查@(\d{2,}:\d{2}:\d{2}\.\d{3})\s+\S", row[6]):
                try:
                    point = timecode_to_ms(stamp)
                    a, b = [timecode_to_ms(t) for t in row[0].split("--")]
                    if a <= point < b:
                        evidence.append(point)
                except ValueError:
                    continue
        terms = MARK.findall(row[3])
        if not terms:
            continue
        try:
            left, right = [timecode_to_ms(v) for v in row[0].split("--")]
            if left >= right:
                raise ValueError
        except ValueError:
            events.append((row[0], "核对事件时间范围"))
            continue
        checked_ranges += 1
        texts = []
        for i in range(bisect_right(ends, left), len(entries)):
            if entries[i].start_ms >= right:
                break
            if entries[i].end_ms > left:
                texts.append(entries[i].text)
        missing = []
        for term in terms:
            words = [w.strip() for w in re.split(r"[/／]", term) if w.strip()]
            if words and not any(w in t for w in words for t in texts):
                missing.append(term)
        if missing:
            events.append((row[0], "未找到 " + "、".join(dict.fromkeys(missing)) + "，回看稿子是否漏了这一步，同义说法可保留，勿改标记"))

    # Break runs at dialogue and long pauses. Only warn once per run.
    active = False
    action_run = unnamed = cursor = last = 0
    recent = set()
    spoken = dialogue or []
    for i, e in enumerate(entries):
        while cursor < len(spoken) and spoken[cursor].end_ms <= last:
            cursor += 1
        interrupted = cursor < len(spoken) and spoken[cursor].start_ms < e.start_ms
        if interrupted or e.start_ms - last >= 5000:
            action_run = unnamed = 0
            active = False
            recent = set()
        last = e.end_ms
        text = e.text.strip().rstrip("，,。！？!?…")
        named = [n for n, start in roster.items() if start <= e.start_ms and n in text]
        if FRAGMENT.fullmatch(text) or PART.match(text):
            actions.append((e.start_text, f"谁做了什么、作用于谁？{e.text}"))
        implicit = LEADING_ACTION.match(text) and not any(text.startswith(n) for n in named)
        recent.update(named)
        action_run = action_run+1 if implicit else 0
        if interrupted and implicit:
            actions.append((e.start_text, f"对白后核对行动者。{e.text}"))
        # One established actor may carry on unnamed. Ask only when nobody or several are in play.
        if action_run == 3 and len(recent) != 1:
            actions.append((entries[i-2].start_text, f"连续三条以动作开头，核对主语至 {e.start_text}"))
        active = active or bool(named)
        unnamed = unnamed+1 if not named and active else 0
        if unnamed == 5:
            people.append((entries[i-4].start_text, f"连续五条未提已知角色，核对至 {e.start_text}，空镜可忽略"))
    if entries:
        for name, start in roster.items():
            if start <= entries[-1].start_ms and not any(name in e.text for e in entries):
                people.append((next(e.start_text for e in entries if e.start_ms >= start), f"本段未见称谓“{name}”，确认是否出场或改称"))
    # A matching word is no evidence of a visual check. Only look for nearby
    # observation records, never assume a downloaded sheet was actually watched.
    evidence.sort()
    pending = []
    for point, priority, label in cue_risks(entries):
        if priority < 4:
            continue
        pos = bisect_right(evidence, point+1500)
        if pos and evidence[pos-1] >= point-1500:
            continue
        pending.append((ms_to_timecode(max(0, point)), f"复核{label}，未见邻近反查记录"))
    groups["关键画面反查"] = pending
    if stats is not None:
        stats.update(names=len(roster), ranges=checked_ranges)
    return groups


def print_narrative_checks(entries, dialogue, root, names, since=0):
    notes = ""
    if root:
        path = Layout(root).notes
        if path.is_file():
            try:
                notes = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError):
                print("## 笔记读取")
                print("- [跳过] 无法读取人物表和关键事件，请核对笔记编码或权限")
    stats = {}
    checks = narrative_checks(entries, dialogue, notes, names, stats=stats, since=since)
    print(f"NARRATIVE_NAMES={stats['names']} KEYWORD_RANGES={stats['ranges']}")
    for index, (title, items) in enumerate(checks.items(), 13):
        print(f"## {index}. {title}（仅供复核，不自动修改）")
        for where, reason in items:
            print(f"- [{where}] {reason}")
