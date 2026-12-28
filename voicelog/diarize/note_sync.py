#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 bisect/dataclasses/difflib/re/zoneinfo；依赖同包 align_merge(单行解析、相似度、融合)、media_time(时刻格式)、
         voiceprint_db 的 SELF_SPEAKER_ID；依赖上级 day_note 的 LOG_LINE_RE / clean_label / is_log_line / note_title
[OUTPUT]: 对外提供 Row、split_note、absorb、assign_speaker、refresh_speakers、render、compose、turn_to_dict、live_from_dict
[POS]: voicelog/diarize 里「笔记 ⇄ 会话档案」的双向同步。笔记随时会被人改、被实时引擎追加；档案记着上次写进笔记的每一行出自哪句。
       absorb 比对两者，把改字、改人名、删行、新增行收回档案；render 从档案生成记录行；compose 把手写文字放回原处。
       全部是纯逻辑，不读写磁盘。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import bisect
import difflib
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .align_merge import (
    LiveLine,
    MergedEntry,
    OfflineTurn,
    SELF_LABEL,
    merge_live_and_offline,
    parse_live_line,
    text_similarity,
)
from .media_time import epoch_to_bj
from .voiceprint_db import SELF_SPEAKER_ID

_VOICELOG_DIR = str(Path(__file__).resolve().parent.parent)
if _VOICELOG_DIR not in sys.path:
    sys.path.insert(0, _VOICELOG_DIR)
from day_note import LOG_LINE_RE, clean_label, is_log_line, note_title  # noqa: E402

_HEADING_RE = re.compile(r"#{1,6}\s")


@dataclass
class Row:
    """笔记里的一条记录行，连同贴在它前后的手写文字。"""
    line: str
    before: list[str] = field(default_factory=list)
    after: list[str] = field(default_factory=list)
    epoch: float = 0.0
    anchor: str = ""                                    # 对应的离线句段或实时行 id，改写后靠它找回位置


def split_note(note: str) -> tuple[list[str], list[Row]]:
    """笔记全文 → (首条记录之前的文字, 各条记录)。手写文字归它上面那条记录；
    紧挨在记录前的标题(如「## 下午」)归它下面那条。"""
    head: list[str] = []
    rows: list[Row] = []
    loose: list[str] = []
    for raw in note.splitlines():
        if not is_log_line(raw):
            loose.append(raw)
            continue
        row = Row(raw.strip())
        if rows:
            cut = len(loose)
            for i in range(len(loose) - 1, -1, -1):
                if _HEADING_RE.match(loose[i]):
                    cut = i
                elif loose[i].strip():
                    break
            rows[-1].after, row.before = loose[:cut], loose[cut:]
        else:
            head = loose
        rows.append(row)
        loose = []
    if rows:
        rows[-1].after = loose
    else:
        head = loose
    return head, rows


# ---------------- 档案条目 ⇄ 数据类 ----------------
def live_from_dict(d: dict[str, Any]) -> LiveLine:
    return LiveLine(
        id=str(d["id"]),
        date_key=str(d["date_key"]),
        epoch=float(d["epoch"]),
        has_seconds=bool(d.get("has_seconds", False)),
        speaker=d.get("speaker"),
        text=str(d["text"]),
        raw_line="",
    )


def _live_to_dict(ln: LiveLine) -> dict[str, Any]:
    return {
        "id": ln.id,
        "date_key": ln.date_key,
        "epoch": ln.epoch,
        "has_seconds": ln.has_seconds,
        "speaker": ln.speaker,
        "text": ln.text,
    }


def turn_to_dict(t: OfflineTurn) -> dict[str, Any]:
    return {
        "id": t.id,
        "file_id": t.file_id,
        "rel_start": t.rel_start,
        "rel_end": t.rel_end,
        "abs_epoch": t.abs_epoch,
        "speaker_id": t.speaker_id,
        "speaker_label": t.speaker_label,
        "text": t.text,
        "confidence": t.confidence,
        "is_self": t.is_self,
    }


def _turn_from_dict(d: dict[str, Any], speakers: dict[str, dict[str, Any]]) -> OfflineTurn:
    sid = str(d["speaker_id"])
    return OfflineTurn(
        id=str(d["id"]),
        file_id=str(d["file_id"]),
        rel_start=float(d["rel_start"]),
        rel_end=float(d["rel_end"]),
        abs_epoch=float(d["abs_epoch"]),
        speaker_id=sid,
        speaker_label=str((speakers.get(sid) or {}).get("label") or d["speaker_label"]),
        text=str(d["text"]),
        confidence=float(d.get("confidence", 1.0)),
        is_self=sid == SELF_SPEAKER_ID,
    )


# ---------------- 档案 → 笔记 ----------------
def _entry_line(entry: MergedEntry, tz_name: str) -> str:
    """合并后的统一行格式：- **HH:MM:SS** [说话人] 内容；只有实时记录的行没有秒。"""
    _, hms, hm = epoch_to_bj(entry.abs_epoch, tz_name=tz_name)
    text = " ".join(entry.text.split())
    return f"- **{hms if entry.has_seconds else hm}** [{clean_label(entry.speaker_label) or SELF_LABEL}] {text}"


def render(session: dict[str, Any]) -> list[dict[str, Any]]:
    """融合当天全部实时行与离线句段，更新并返回 session["rendered"]：每行的文字，以及它出自哪些句段、哪些实时行。"""
    speakers = session["speakers"]
    merged, stats = merge_live_and_offline(
        [live_from_dict(d) for d in session["live_lines"]],
        [
            _turn_from_dict(d, speakers)
            for d in session["offline_turns"]
            if not (speakers.get(str(d["speaker_id"])) or {}).get("hidden")
        ],
    )
    session["rendered"] = [
        {
            "line": _entry_line(e, str(session["tz_name"])),
            "turns": list(e.offline_turn_ids),
            "lives": [e.id] if e.source == "live" else list(e.shadowed_live_ids),
            "epoch": round(e.abs_epoch, 3),
        }
        for e in merged
    ]
    session["merge_stats"] = {
        "live_input": stats.live_input,
        "offline_input": stats.offline_input,
        "overlap_merged": stats.overlap_merged,
        "live_only_kept": stats.live_only_kept,
        "offline_self_added": stats.offline_self_added,
        "offline_other_added": stats.offline_other_added,
        "total_rendered": len(merged),
    }
    return session["rendered"]


def compose(date_key: str, head: list[str], rows: list[Row], rendered: list[dict[str, Any]]) -> str:
    """记录行 + 手写文字 → 笔记全文。手写文字跟着它原来挨着的那条记录走；那条已不显示时，按时刻就近安放。"""
    place: dict[str, int] = {}
    for i, entry in enumerate(rendered):
        for key in (*entry["turns"], *entry["lives"]):
            place.setdefault(key, i)
    epochs = [entry["epoch"] for entry in rendered]
    above: dict[int, list[str]] = {}
    below: dict[int, list[str]] = {}
    for row in rows:
        if not (row.before or row.after):
            continue
        at = place.get(row.anchor)
        if at is None:                                  # 下标 -1 表示放在所有记录之前
            below.setdefault(bisect.bisect_right(epochs, row.epoch) - 1, []).extend(row.before + row.after)
        else:
            above.setdefault(at, []).extend(row.before)
            below.setdefault(at, []).extend(row.after)

    if any(ln.strip() for ln in head):
        out = head + ([""] if head[-1].strip() else [])
    else:
        out = note_title(date_key).splitlines()
    out += below.get(-1, [])
    for i, entry in enumerate(rendered):
        out += above.get(i, [])
        out.append(entry["line"])
        out += below.get(i, [])
    return "\n".join(out) + "\n"


# ---------------- 笔记 → 档案 ----------------
def _parts(line: str) -> tuple[tuple[str, str, str | None], str | None, str]:
    """记录行 → (时刻, 说话人标签, 内容)。"""
    m = LOG_LINE_RE.match(line.strip())
    assert m is not None
    return (m.group(1), m.group(2), m.group(3)), (m.group(4) or "").strip() or None, m.group(5).strip()


def _pair(old: list[str], new: list[str]) -> dict[int, int]:
    """现有各行分别对应上次写入的哪一行：{现有下标: 上次下标}。对不上的现有行是新增的，对不上的上次行是被删的。"""
    pairs: dict[int, int] = {}
    blocks: list[tuple[list[int], list[int]]] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag == "equal":
            pairs.update(zip(range(j1, j2), range(i1, i2)))
        else:
            blocks.append((list(range(i1, i2)), list(range(j1, j2))))

    # 挪了位置但一字不差的，仍是同一条
    spare: dict[str, list[int]] = {}
    for olds, _ in blocks:
        for i in olds:
            spare.setdefault(old[i], []).append(i)
    for _, news in blocks:
        for j in news:
            if spare.get(new[j]):
                pairs[j] = spare[new[j]].pop(0)

    # 同一处、同一时刻、内容相近的，是改过的同一条；该处只剩一对一时，时刻或内容有一样对得上即可
    used = set(pairs.values())
    for olds, news in blocks:
        olds = [i for i in olds if i not in used]
        news = [j for j in news if j not in pairs]
        single = len(olds) == len(news) == 1
        by_time: dict[tuple[str, str, str | None], list[int]] = {}
        for i in olds:
            by_time.setdefault(_parts(old[i])[0], []).append(i)
        for j in news:
            stamp, _, text = _parts(new[j])
            rivals = [(text_similarity(_parts(old[i])[2], text)[0], i) for i in by_time.get(stamp, ()) if i not in used]
            sim, i = max(rivals, key=lambda r: r[0], default=(0.0, -1))
            if i < 0 and single:
                i = olds[0]
                sim = text_similarity(_parts(old[i])[2], text)[0]
            if i >= 0 and (sim >= 0.3 or (single and stamp in by_time)):
                pairs[j] = i
                used.add(i)
    return pairs


def _legacy_rendered(session: dict[str, Any]) -> list[dict[str, Any]]:
    """旧版档案只存了写进笔记的整行文字，按时刻与说话人找回每行出自哪句。"""
    lines = [ln for ln in session.pop("rendered_lines", None) or [] if is_log_line(ln)]
    if not lines:
        return []
    tz = str(session["tz_name"])
    sources: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
    for d in session["offline_turns"]:
        t = _turn_from_dict(d, session["speakers"])
        sources.setdefault((epoch_to_bj(t.abs_epoch, tz)[1], t.speaker_label), []).append(("turns", t.id, t.text))
    for d in session["live_lines"]:
        ln = live_from_dict(d)
        _, hms, hm = epoch_to_bj(ln.epoch, tz)
        sources.setdefault((hms if ln.has_seconds else hm, ln.speaker or SELF_LABEL), []).append(("lives", ln.id, ln.text))
    out = []
    for line in lines:
        entry: dict[str, Any] = {"line": line, "turns": [], "lives": [], "epoch": 0.0}
        stamp, label, text = _parts(line)
        rivals = sources.get((":".join(p for p in stamp if p), label or SELF_LABEL)) or []
        if rivals:
            hit = max(rivals, key=lambda r: (r[2] == text, text_similarity(r[2], text)[0]))
            rivals.remove(hit)
            entry[hit[0]].append(hit[1])
        out.append(entry)
    return out


def assign_speaker(session: dict[str, Any], turn: dict[str, Any], label: str | None) -> None:
    """按笔记里手写的人名改一句话的归属：当天有这个人就归他；没有就新建一个只在当天有效的。"""
    name = label or SELF_LABEL
    known = (sid for sid, info in session["speakers"].items() if info.get("label") == name)
    sid = SELF_SPEAKER_ID if name == SELF_LABEL else next(known, f"manual:{name}")
    session["speakers"].setdefault(sid, {"speaker_id": sid, "label": name})
    turn.update(speaker_id=sid, speaker_label=name, is_self=sid == SELF_SPEAKER_ID, speaker_fixed=True)


def absorb(session: dict[str, Any], head: list[str], rows: list[Row], previous: str = "") -> None:
    """把上次写入之后笔记上发生的改动收进档案，并给每条记录标上它对应的句段。

    · 改了字、改了人名、改了时刻：改对应的句段；· 新出现的行：收为实时原话；· 不见了的行：视为用户删除。
    两种情形不当作删除：笔记不在了，或只有对不上的新记录(被移走后另起了一份)；笔记里又出现了
    previous(上次改写前的全文)才有的旧行，说明编辑器用旧内容盖了回来，这些旧行本身也不再收一遍。
    一次删掉大半时照删，但在档案的 removed 里留底：真是误删，声音原件可能已经不在了。"""
    date_key = str(session["date_key"])
    tz = ZoneInfo(str(session["tz_name"]))
    base = session.get("rendered") or _legacy_rendered(session)
    written = {str(e["line"]) for e in base}
    stale = {r.line for r in split_note(previous)[1]} - written if base else set()
    pairs = _pair([str(e["line"]) for e in base], [r.line for r in rows])
    turns = {str(t["id"]): t for t in session["offline_turns"]}
    lives = {str(x["id"]): x for x in session["live_lines"]}

    dead: set[str] = set()
    gone = set(range(len(base))) - set(pairs.values())
    cleared = not rows and any(ln.strip() for ln in head)   # 记录行删光了，标题或手写文字还在
    if (pairs or cleared) and not any(r.line in stale for r in rows):
        for i in gone:
            dead.update(base[i]["turns"], base[i]["lives"])
        if len(gone) > max(20, len(base) // 2) or cleared:
            session.setdefault("removed", []).extend(x for k, x in {**turns, **lives}.items() if k in dead)

    seq = len(lives)
    for j, row in enumerate(rows):
        now = parse_live_line(row.line, date_key, tz, "")
        assert now is not None
        row.epoch = now.epoch
        entry = base[pairs[j]] if j in pairs else {"line": "", "turns": [], "lives": []}
        if row.line in stale:
            row.anchor = next(iter((*entry["turns"], *entry["lives"])), "")
            continue
        turn = next((turns[k] for k in entry["turns"] if k in turns), None)
        live = next((lives[k] for k in entry["lives"] if k in lives), None)
        if turn is None and live is None:
            while f"live-{date_key}-{seq}" in lives:
                seq += 1
            live = _live_to_dict(now) | {"id": f"live-{date_key}-{seq}"}
            lives[live["id"]] = live
        elif row.line != entry["line"]:
            was_stamp, was_label, was_text = _parts(entry["line"])
            stamp, label, text = _parts(row.line)
            if turn is not None:
                if text != was_text:
                    turn.update(text=text, text_fixed=True)
                    dead.update(entry["lives"])         # 已人工改定，折叠在它名下的实时原话不再另行出现
                if label != was_label:
                    assign_speaker(session, turn, label)
                if stamp != was_stamp:
                    turn["abs_epoch"] = now.epoch
            else:
                assert live is not None
                live.update(text=text, speaker=None if label == SELF_LABEL else label)
                if stamp != was_stamp:
                    live.update(epoch=now.epoch, has_seconds=now.has_seconds)
        row.anchor = str((turn if turn is not None else live)["id"])  # type: ignore[index]

    session["offline_turns"] = [t for k, t in turns.items() if k not in dead]
    session["live_lines"] = [x for k, x in lives.items() if k not in dead]


def refresh_speakers(session: dict[str, Any]) -> None:
    """说话人名单以当天实际留下的句段为准：重算句数与时长，名下已无句段的移除，其声纹样本一并移除。"""
    tally: dict[str, list[dict[str, Any]]] = {}
    for t in session["offline_turns"]:
        tally.setdefault(str(t["speaker_id"]), []).append(t)
    speakers = {}
    for sid, own in tally.items():
        info = session["speakers"].get(sid) or {}
        speakers[sid] = {
            "speaker_id": sid,
            "label": info.get("label") or own[0]["speaker_label"],
            "is_self": sid == SELF_SPEAKER_ID,
            "hidden": bool(info.get("hidden", False)),
            "turn_count": len(own),
            "duration_sec": round(sum(float(t["rel_end"]) - float(t["rel_start"]) for t in own), 2),
            "clips": info.get("clips") or [],
            "centroid": info.get("centroid") or "",
        }
    session["speakers"] = speakers
    alive = {str(t["id"]) for t in session["offline_turns"]}
    session["turn_embeddings"] = {k: v for k, v in session["turn_embeddings"].items() if k in alive}
