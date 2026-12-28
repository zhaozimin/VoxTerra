#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 bisect/datetime/zoneinfo/re/difflib/statistics；依赖上级 day_note 的 LOG_LINE_RE 行格式；读取现有工作日志行与离线识别句段
[OUTPUT]: 对外提供 LiveLine / OfflineTurn / AnchorCalibration / MergedEntry / MergeStats、
          parse_live_line / parse_live_lines / align_with_live_anchors / merge_live_and_offline
[POS]: voicelog/diarize 的「实时锚点时钟锁定 + 重叠区间智能融合」核心引擎。
       解决白天实时言壤与夜间离线 MP3/MP4 重叠的两大难题：① 用白天 NTP 精确日志反向锁死录音笔真实北京时间，
       证据只认全场唯一的句子，且必须明显强过次优解；② 重叠区间不丢他人、不丢机主、不双份重复，支持 1对多 / 多对1 切句粒度差异对齐。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import bisect
import datetime as dt
import difflib
import re
import statistics
import sys
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

_VOICELOG_DIR = str(Path(__file__).resolve().parent.parent)
if _VOICELOG_DIR not in sys.path:
    sys.path.insert(0, _VOICELOG_DIR)
from day_note import LOG_LINE_RE  # noqa: E402

BJ_TZ_NAME = "Asia/Shanghai"

_NORM_STRIP_RE = re.compile(r"[^\u3400-\u4dbf\u4e00-\u9fffa-z0-9]+", re.I)

SELF_LABEL = "我"


@dataclass(frozen=True)
class LiveLine:
    """工作日志中已存在的实时言壤记录行。"""
    id: str
    date_key: str
    epoch: float
    has_seconds: bool
    speaker: str | None
    text: str
    raw_line: str


@dataclass(frozen=True)
class OfflineTurn:
    """离线批处理产出的单条带说话人句段。"""
    id: str
    file_id: str
    rel_start: float        # 相对音频文件开头的秒数
    rel_end: float
    abs_epoch: float        # 经过时间解析/锚点校准后的绝对 UTC epoch
    speaker_id: str         # 稳定内部 ID，如 "me" / "contact:laowang" / "cluster:A"
    speaker_label: str      # 展示标签，如 "我" / "老王" / "说话人 A"
    text: str
    confidence: float = 1.0
    is_self: bool = False


@dataclass(frozen=True)
class AnchorMatch:
    """单对实时锚点匹配证据。"""
    offline_id: str
    live_id: str
    rel_start: float
    live_epoch: float
    implied_offset_sec: float
    similarity: float


@dataclass(frozen=True)
class AnchorCalibration:
    """1D-RANSAC 实时锚点时钟校准结果。"""
    locked: bool
    offset_sec: float                  # 需加到 initial_start_epoch 上的秒数
    drift_rate: float = 0.0            # 线性时钟漂移率(秒/秒)，默认 0
    inlier_count: int = 0
    median_residual_sec: float = 0.0
    anchors: list[AnchorMatch] = field(default_factory=list)
    reason: str = ""

    def map_epoch(self, initial_start_epoch: float, rel_start: float) -> float:
        """把文件内相对秒数映射为校准后的绝对 UTC epoch。"""
        base = initial_start_epoch + self.offset_sec
        return base + rel_start * (1.0 + self.drift_rate)


@dataclass(frozen=True)
class MergedEntry:
    """合并后的单条规范时间轴条目。"""
    id: str
    abs_epoch: float
    has_seconds: bool
    speaker_id: str
    speaker_label: str
    text: str
    source: str                        # "offline" | "live" | "merged"
    shadowed_live_ids: tuple[str, ...] = ()
    offline_turn_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class MergeStats:
    """单次合并统计，用于 UI 与日志透明度展示。"""
    live_input: int
    offline_input: int
    overlap_merged: int
    live_only_kept: int
    offline_self_added: int
    offline_other_added: int


def normalize_text(text: str) -> str:
    """剥离标点空格并转小写，供跨模型文本相似度对比。"""
    return _NORM_STRIP_RE.sub("", (text or "").lower())


def _bigrams(s: str) -> set[str]:
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def text_similarity(a: str, b: str) -> tuple[float, float]:
    """返回 (综合相似度, 短文本被长文本包含率)，兼顾中文同音字与切句长短差。"""
    na, nb = normalize_text(a), normalize_text(b)
    if not na or not nb:
        return 0.0, 0.0
    if na == nb:
        return 1.0, 1.0
    ba, bb = _bigrams(na), _bigrams(nb)
    inter = len(ba & bb)
    union = len(ba | bb)
    jaccard = inter / union if union else 0.0
    # 包含率：当实时切得碎、离线连成一句时，短串 bigram 大部分落在长串内
    min_b = min(len(ba), len(bb))
    containment = inter / min_b if min_b else 0.0
    # 快速剪枝：bigram 毫无交集且长度不短时直接返回，避免无谓 SequenceMatcher 开销
    if jaccard < 0.08 and containment < 0.20 and min(len(na), len(nb)) >= 6:
        return jaccard, containment
    seq = difflib.SequenceMatcher(None, na, nb).ratio()
    return max(seq, jaccard), max(containment, seq)


def parse_live_line(raw: str, date_key: str, tz: ZoneInfo, line_id: str) -> LiveLine | None:
    """单行笔记 → LiveLine；不是记录行、没有内容或时刻不合法时返回 None。"""
    m = LOG_LINE_RE.match(raw.strip())
    if not m:
        return None
    hh, mm, ss, speaker, body = m.groups()
    if not (body or "").strip():
        return None
    try:
        day = dt.date.fromisoformat(date_key)
        # 「时:分」没有秒级信息，取该分钟中点，误差对称在 ±30 秒
        when = dt.datetime(day.year, day.month, day.day, int(hh), int(mm), int(ss) if ss else 30, tzinfo=tz)
    except ValueError:
        return None
    return LiveLine(
        id=line_id,
        date_key=date_key,
        epoch=when.timestamp(),
        has_seconds=ss is not None,
        speaker=speaker.strip() if speaker else None,
        text=body.strip(),
        raw_line=raw.strip(),
    )


def parse_live_lines(
    md_text: str,
    date_key: str,
    tz_name: str = BJ_TZ_NAME,
) -> list[LiveLine]:
    """解析某自然日工作日志中的现有记录行（兼容 HH:MM 实时行与 HH:MM:SS 合并行）。"""
    tz = ZoneInfo(tz_name or BJ_TZ_NAME)
    parsed = (
        parse_live_line(raw, date_key, tz, f"live-{date_key}-{i}") for i, raw in enumerate(md_text.splitlines())
    )
    return [ln for ln in parsed if ln is not None]


def align_with_live_anchors(
    offline_turns: list[OfflineTurn],
    live_lines: list[LiveLine],
    initial_start_epoch: float,
    *,
    tolerance_sec: float = 95.0,
    min_inliers: int = 3,
    min_chars: int = 5,
    min_uniqueness: float = 0.12,
    min_dominance: float = 2.0,
) -> AnchorCalibration:
    """用白天实时言壤 NTP 时间戳通过 1D-RANSAC 反向锁死离线录音笔的绝对真实北京时间。
    能纠正分钟级误差、8 小时时区错偏甚至录音笔重置到 2020 年的极端时钟漂移。

    「好的」「我看看」这类口头语一天出现几十次，任意平移都能凑出几对。两道闸挡住凑巧：
      · 唯一性：一句话在别的时段也有差不多像的实时行(相似度差不足 min_uniqueness)，就不当锚点；
      · 压倒性：最优平移的证据权重须达到次优平移的 min_dominance 倍，否则沿用文件自带时间。"""
    live_self = [
        ln for ln in live_lines
        if (ln.speaker is None or ln.speaker == SELF_LABEL) and len(normalize_text(ln.text)) >= min_chars
    ]
    if not live_self or not offline_turns:
        return AnchorCalibration(locked=False, offset_sec=0.0, reason="缺少足够的白天实时记录作为锚点")

    # 优先使用已标记为「我」的离线句段；若尚未区分出「我」则放开全部句段（fail-open）
    off_self = [t for t in offline_turns if t.is_self and len(normalize_text(t.text)) >= min_chars]
    if len(off_self) < min_inliers:
        off_self = [t for t in offline_turns if len(normalize_text(t.text)) >= min_chars]
    if not off_self:
        return AnchorCalibration(locked=False, offset_sec=0.0, reason="离线有效长句不足，跳过锚点锁定")

    # 1. 候选锚点文本指纹配对
    live_norm = [(ln, normalize_text(ln.text), _bigrams(normalize_text(ln.text))) for ln in live_self]
    candidates: list[AnchorMatch] = []

    for turn in off_self:
        nt = normalize_text(turn.text)
        bt = _bigrams(nt)
        if not bt:
            continue
        scored: list[AnchorMatch] = []
        for ln, nl, bl in live_norm:
            if not bl:
                continue
            inter = len(bt & bl)
            if inter == 0:
                continue
            quick_contain = inter / min(len(bt), len(bl))
            if quick_contain < 0.30:
                continue
            sim, contain = text_similarity(nt, nl)
            min_len = min(len(nt), len(nl))
            thresh = 0.45 if min_len >= 12 else 0.56
            score = max(sim, contain * 0.90 if min_len >= 8 else sim)
            if score < thresh:
                continue
            scored.append(
                AnchorMatch(
                    offline_id=turn.id,
                    live_id=ln.id,
                    rel_start=turn.rel_start,
                    live_epoch=ln.epoch,
                    implied_offset_sec=ln.epoch - (initial_start_epoch + turn.rel_start),
                    similarity=round(score, 4),
                )
            )
        if not scored:
            continue
        best = max(scored, key=lambda m: m.similarity)
        rival = max(
            (m.similarity for m in scored if abs(m.live_epoch - best.live_epoch) > tolerance_sec),
            default=0.0,
        )
        if best.similarity - rival >= min_uniqueness:
            candidates.append(best)

    if len(candidates) < 2:
        return AnchorCalibration(
            locked=False,
            offset_sec=0.0,
            reason=f"文本锚点候选仅 {len(candidates)} 条，不足以锁定偏移",
        )

    # 2. 1D-RANSAC 共识簇搜索：找内点权重和最大的平移量 offset_sec，并留意离它足够远的次优平移
    candidates.sort(key=lambda m: m.implied_offset_sec)
    offsets = [c.implied_offset_sec for c in candidates]
    clusters: list[tuple[float, float, list[AnchorMatch]]] = []
    for c0 in offsets:
        lo = bisect.bisect_left(offsets, c0 - tolerance_sec)
        hi = bisect.bisect_right(offsets, c0 + tolerance_sec)
        # 同一 live_id 只记一次最高分，防止重复套话刷票
        dedup: dict[str, AnchorMatch] = {}
        for m in candidates[lo:hi]:
            prev = dedup.get(m.live_id)
            if prev is None or m.similarity > prev.similarity:
                dedup[m.live_id] = m
        clusters.append((sum(m.similarity for m in dedup.values()), c0, list(dedup.values())))
    best_weight, best_c0, best_inliers = max(clusters, key=lambda c: c[0])
    rival_weight = max((w for w, c0, _ in clusters if abs(c0 - best_c0) > 2 * tolerance_sec), default=0.0)

    best_inliers.sort(key=lambda m: m.rel_start)
    span_sec = (best_inliers[-1].rel_start - best_inliers[0].rel_start) if len(best_inliers) >= 2 else 0.0
    strong_pair = (
        len(best_inliers) == 2
        and all(m.similarity >= 0.72 for m in best_inliers)
        and span_sec >= 60.0
    )
    if len(best_inliers) < min_inliers and not strong_pair:
        return AnchorCalibration(
            locked=False,
            offset_sec=0.0,
            inlier_count=len(best_inliers),
            anchors=best_inliers,
            reason=f"共识锚点仅 {len(best_inliers)} 条(< {min_inliers})，沿用元数据时间",
        )

    if best_weight < min_dominance * rival_weight:
        return AnchorCalibration(
            locked=False,
            offset_sec=0.0,
            inlier_count=len(best_inliers),
            anchors=best_inliers,
            reason="锚点证据不足以排除巧合，沿用元数据时间",
        )

    offset_sec = float(statistics.median(m.implied_offset_sec for m in best_inliers))
    residuals = [abs(m.implied_offset_sec - offset_sec) for m in best_inliers]
    med_res = float(statistics.median(residuals))

    # 3. 若锚点跨度 ≥ 1 小时且 ≥ 5 个，用最小二乘评估晶振线性漂移(上限 0.5% 防过拟合)
    drift_rate = 0.0
    if len(best_inliers) >= 5 and span_sec >= 3600.0:
        xs = [m.rel_start for m in best_inliers]
        ys = [m.implied_offset_sec for m in best_inliers]
        mx = statistics.mean(xs)
        my = statistics.mean(ys)
        denom = sum((x - mx) ** 2 for x in xs)
        if denom > 0:
            slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom
            if abs(slope) < 0.005:
                intercept = my - slope * mx
                # 仅当线性模型明显降低中位残差时才启用漂移补偿
                lin_res = statistics.median(abs((y - (intercept + slope * x))) for x, y in zip(xs, ys))
                if lin_res + 5.0 < med_res:
                    drift_rate = slope
                    offset_sec = intercept
                    med_res = float(lin_res)

    return AnchorCalibration(
        locked=True,
        offset_sec=round(offset_sec, 2),
        drift_rate=drift_rate,
        inlier_count=len(best_inliers),
        median_residual_sec=round(med_res, 2),
        anchors=best_inliers,
        reason=(
            f"已命中 {len(best_inliers)} 个白天实时锚点，时钟修正 {offset_sec:+.1f}s"
            f"（中位残差 {med_res:.1f}s）"
        ),
    )


_WORD_RE = re.compile(r"[A-Za-z0-9]+|[^\W_]")     # 汉字按字、外文按词


def _words(text: str) -> list[str]:
    return [w.lower() for w in _WORD_RE.findall(text or "")]


class _Track:
    """离线全部句段首尾相接成一条词流，按相邻两词建索引，供实时行快速定位「离线在哪说过这些」。"""

    def __init__(self, turns: list[OfflineTurn]) -> None:
        self.is_self = [t.is_self for t in turns]
        self.owner: list[int] = []                      # 第几个词 → 属于哪句
        self.starts = [0]                               # 第几句 → 从第几个词开始
        self.mine = [0]                                 # 前若干个词里有多少出自机主
        self.words: list[str] = []
        for j, t in enumerate(turns):
            for w in _words(t.text):
                self.words.append(w)
                self.owner.append(j)
                self.mine.append(self.mine[-1] + (1 if t.is_self else 0))
            self.starts.append(len(self.words))
        self.at: dict[tuple[str, str], list[int]] = {}
        for i, pair in enumerate(zip(self.words, self.words[1:])):
            self.at.setdefault(pair, []).append(i)

    def chain(self, line: list[str], lo: int, hi: int) -> list[tuple[int, int]]:
        """line 与词流 [lo, hi) 之间次序一致、落点连贯的「相邻两词」匹配链 [(line 下标, 词流下标)]。
        「我们」「这个」到处都有：孤零零跳到远处的匹配，跳跃的扣分大于它的得分，进不了链。"""
        hits: list[tuple[int, int]] = []
        for k, pair in enumerate(zip(line, line[1:])):
            spots = self.at.get(pair, ())
            hits.extend((k, p) for p in spots[bisect.bisect_left(spots, lo):bisect.bisect_left(spots, hi - 1)])
        scores: list[float] = []
        back: list[int] = []
        for k, p in hits:
            best, prev = 0.0, -1
            for h, (k0, p0) in enumerate(hits[:len(scores)]):
                if k0 < k and p0 < p:
                    s = scores[h] - min(3.0, 0.05 * abs((k - k0) - (p - p0)))
                    if s > best:
                        best, prev = s, h
            scores.append(best + (1.0 if self.is_self[self.owner[p]] else 0.8))
            back.append(prev)
        out: list[tuple[int, int]] = []
        i = max(range(len(hits)), key=scores.__getitem__, default=-1)
        while i >= 0:
            out.append(hits[i])
            i = back[i]
        return out[::-1]


def _unheard(text: str, track: _Track, near: range, offs: list[OfflineTurn]) -> tuple[str, int | None]:
    """一条机主实时行里离线没有的部分，以及离线里说同一件事的那句(下标)。
    离线完全没有这句话时返回 (原文, None)；离线全都有时返回 ("", 下标)。"""
    line = _words(text)
    if len(line) >= 3:
        links = track.chain(line, track.starts[near.start], track.starts[near.stop])
        own = [track.owner[p] for _, p in links if track.is_self[track.owner[p]]]
        if own:
            # 链上相邻两点之间：实时有而离线没有对应篇幅的，是离线漏录；篇幅相当的，只是用字识别不同
            gaps = [
                (k0 + 2, k, track.mine[p] - track.mine[min(p, p0 + 2)])
                for (k0, p0), (k, p) in zip(links, links[1:])
            ]
            # 首尾两端只有一侧对得上，那一侧的离线内容可能是另一句话：还要有几个字相同才算用字不同
            (head, first), (tail, last) = links[0], links[-1]
            before = track.words[track.starts[track.owner[first]]:first]
            after = track.words[last + 2:track.starts[track.owner[last + 1] + 1]]
            for a, b, there in ((0, head, before[-2 * head:]), (tail + 2, len(line), after[:2 * len(line)])):
                same = difflib.SequenceMatcher(None, line[a:b], there, autojunk=False).get_matching_blocks()
                gaps.append((a, b, len(there) if sum(m.size for m in same) >= 0.25 * (b - a) else 0))
            missing = sorted((a, b) for a, b, room in gaps if b - a >= 3 and room < 0.6 * (b - a))
            heard = len(line) - 1 - sum(b - a for a, b in missing)
            # 只有「我觉得」「然后我们」这样三四个字对得上时，不足以证明说的是同一件事，不拿它拆句
            if len(links) >= max(4 if missing else 2, 0.35 * heard):
                return _cut(text, missing), max(set(own), key=own.count)
    # 极短的话，或用字差异大到连不成链：整句比一次
    whole = normalize_text(text)
    scored = [(text_similarity(whole, offs[j].text)[0], j) for j in near if offs[j].is_self]
    sim, j = max(scored, default=(0.0, -1))
    if sim >= 0.48 and len(normalize_text(offs[j].text)) >= 0.6 * len(whole):
        return "", j
    return text, None


def _cut(text: str, spans: list[tuple[int, int]]) -> str:
    """按词下标取出原文片段，连同其后标点；多段之间用省略号相连，表示中间的内容在离线句段里。"""
    at = [m.span() for m in _WORD_RE.finditer(text)]
    parts = [text[at[a][0]:at[b][0] if b < len(at) else len(text)].strip() for a, b in spans]
    return "…".join(p for p in parts if p)


def merge_live_and_offline(
    live_lines: list[LiveLine],
    offline_turns: list[OfflineTurn],
    *,
    window_sec: float = 90.0,
) -> tuple[list[MergedEntry], MergeStats]:
    """智能融合白天实时行与夜间离线句段：
    - 离线句段全部原样保留，时间精确到秒；他人句段绝不与实时行去重；
    - 机主实时行与 ±window_sec 内的离线词流对齐：离线已有的部分不再重复，离线漏录的部分留在原来的时刻，
      离线整句都没有(未戴录音笔的时段)时整行保留。两边切句粒度不同(1 对多、多对 1)不影响对齐。"""
    lives = sorted(live_lines, key=lambda x: x.epoch)
    offs = sorted(offline_turns, key=lambda x: x.abs_epoch)
    epochs = [t.abs_epoch for t in offs]
    track = _Track(offs)

    merged: list[MergedEntry] = []
    shadows: dict[int, list[str]] = {}
    for ln in lives:
        label = ln.speaker or SELF_LABEL
        text = ln.text
        near = range(
            bisect.bisect_left(epochs, ln.epoch - window_sec), bisect.bisect_right(epochs, ln.epoch + window_sec)
        )
        if label == SELF_LABEL and near:
            text, home = _unheard(text, track, near, offs)
            if home is not None and not text:
                shadows.setdefault(home, []).append(ln.id)
                continue
        merged.append(
            MergedEntry(
                id=ln.id,
                abs_epoch=ln.epoch,
                has_seconds=ln.has_seconds,
                speaker_id="me" if label == SELF_LABEL else f"live:{label}",
                speaker_label=label,
                text=text,
                source="live",
            )
        )
    live_only_kept = len(merged)

    for j, turn in enumerate(offs):
        merged.append(
            MergedEntry(
                id=f"{'m' if j in shadows else 'o'}-{turn.id}",
                abs_epoch=turn.abs_epoch,
                has_seconds=True,
                speaker_id=turn.speaker_id,
                speaker_label=turn.speaker_label,
                text=turn.text,
                source="merged" if j in shadows else "offline",
                shadowed_live_ids=tuple(shadows.get(j, ())),
                offline_turn_ids=(turn.id,),
            )
        )

    merged.sort(key=lambda e: (e.abs_epoch, 0 if e.source != "live" else 1))
    stats = MergeStats(
        live_input=len(live_lines),
        offline_input=len(offline_turns),
        overlap_merged=len(shadows),
        live_only_kept=live_only_kept,
        offline_self_added=sum(1 for j, t in enumerate(offs) if t.is_self and j not in shadows),
        offline_other_added=sum(1 for t in offs if not t.is_self),
    )
    return merged, stats
