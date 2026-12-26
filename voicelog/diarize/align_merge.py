#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 datetime/zoneinfo/re/difflib/math/statistics；读取现有工作日志行与离线识别句段
[OUTPUT]: 对外提供 LiveLine / OfflineTurn / AnchorCalibration / MergedEntry / MergeStats、
          parse_live_lines / align_with_live_anchors / merge_live_and_offline
[POS]: voicelog/diarize 的「实时锚点时钟锁定 + 重叠区间智能融合」核心引擎。
       解决白天实时言壤与夜间离线 MP3/MP4 重叠的两大难题：① 用白天 NTP 精确日志反向锁死录音笔真实北京时间；
       ② 重叠区间不丢他人、不丢机主、不双份重复，支持 1对多 / 多对1 切句粒度差异对齐。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import datetime as dt
import difflib
import math
import re
import statistics
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

BJ_TZ_NAME = "Asia/Shanghai"

# 兼容两代工作日志行格式：
#   旧实时行：- **14:15** 今天先理清方案。
#   新合并行：- **14:15:08** [我] 今天先理清方案。
_LOG_LINE_RE = re.compile(
    r"^- \*\*(\d{1,2}):(\d{2})(?::(\d{2}))?\*\*\s*(?:\[([^\]]+)\]\s*)?(.*)$"
)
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


def parse_live_lines(
    md_text: str,
    date_key: str,
    tz_name: str = BJ_TZ_NAME,
) -> list[LiveLine]:
    """解析某自然日工作日志中的现有记录行（兼容 HH:MM 实时行与 HH:MM:SS 合并行）。"""
    tz = ZoneInfo(tz_name or BJ_TZ_NAME)
    try:
        y, mo, day = (int(x) for x in date_key.split("-"))
    except ValueError:
        return []

    out: list[LiveLine] = []
    for idx, raw in enumerate(md_text.splitlines()):
        s = raw.strip()
        m = _LOG_LINE_RE.match(s)
        if not m:
            continue
        hh, mm, ss_str, spk, body = m.groups()
        body = (body or "").strip()
        if not body:
            continue
        has_sec = ss_str is not None
        ss = int(ss_str) if has_sec else 30  # HH:MM 无秒级信息时取该分钟中点，对称误差 ±30s
        try:
            ts = dt.datetime(y, mo, day, int(hh), int(mm), ss, tzinfo=tz).timestamp()
        except ValueError:
            continue
        out.append(
            LiveLine(
                id=f"live-{date_key}-{idx}",
                date_key=date_key,
                epoch=ts,
                has_seconds=has_sec,
                speaker=spk.strip() if spk else None,
                text=body,
                raw_line=s,
            )
        )
    return out


def align_with_live_anchors(
    offline_turns: list[OfflineTurn],
    live_lines: list[LiveLine],
    initial_start_epoch: float,
    *,
    tolerance_sec: float = 95.0,
    min_inliers: int = 3,
    min_chars: int = 5,
) -> AnchorCalibration:
    """用白天实时言壤 NTP 时间戳通过 1D-RANSAC 反向锁死离线录音笔的绝对真实北京时间。
    能纠正分钟级误差、8 小时时区错偏甚至录音笔重置到 2020 年的极端时钟漂移。"""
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
        best: AnchorMatch | None = None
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
            implied = ln.epoch - (initial_start_epoch + turn.rel_start)
            cand = AnchorMatch(
                offline_id=turn.id,
                live_id=ln.id,
                rel_start=turn.rel_start,
                live_epoch=ln.epoch,
                implied_offset_sec=implied,
                similarity=round(score, 4),
            )
            if best is None or cand.similarity > best.similarity:
                best = cand
        if best is not None:
            candidates.append(best)

    if len(candidates) < 2:
        return AnchorCalibration(
            locked=False,
            offset_sec=0.0,
            reason=f"文本锚点候选仅 {len(candidates)} 条，不足以锁定偏移",
        )

    # 2. 1D-RANSAC 共识簇搜索：找内点权重和最大的平移量 offset_sec
    best_inliers: list[AnchorMatch] = []
    best_weight = -1.0
    for seed in candidates:
        c0 = seed.implied_offset_sec
        inliers = [c for c in candidates if abs(c.implied_offset_sec - c0) <= tolerance_sec]
        # 同一 live_id 只记一次最高分，防止重复套话刷票
        dedup: dict[str, AnchorMatch] = {}
        for m in inliers:
            prev = dedup.get(m.live_id)
            if prev is None or m.similarity > prev.similarity:
                dedup[m.live_id] = m
        uniq = list(dedup.values())
        weight = sum(m.similarity for m in uniq)
        if weight > best_weight:
            best_weight = weight
            best_inliers = uniq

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


def merge_live_and_offline(
    live_lines: list[LiveLine],
    offline_turns: list[OfflineTurn],
    *,
    window_sec: float = 90.0,
) -> tuple[list[MergedEntry], MergeStats]:
    """智能融合白天实时行与夜间离线句段（单文件合并 D3 方案）：
    - 非机主离线句段(他人) 100% 保留，绝不与实时行去重；
    - 机主离线句段在 ±window_sec 内与实时行做 1:1 / 1:N / N:1 文本重叠对齐：
        * 重叠时合为唯一条目（优先更完整的文本 + 精确离线秒级时间戳），被折叠实时行记录在 shadowed_live_ids；
        * 未重叠的实时行（离线漏录/未戴录音笔时段）100% 保留；
        * 未重叠的离线机主句段（离开电脑/实时麦漏录）100% 补全。
    """
    live_sorted = sorted(live_lines, key=lambda x: x.epoch)
    off_sorted = sorted(offline_turns, key=lambda x: x.abs_epoch)

    # 记录每条 live 行被哪条 offline_self 认领，以及每条 offline_self 认领了哪些 live 行
    claimed_live: set[str] = set()
    off_to_lives: dict[str, list[LiveLine]] = {}

    # 1. 对每条离线机主句段，在时间窗内搜索重叠实时行（允许 1 条离线句吸收多条碎实时行）
    for turn in off_sorted:
        if not turn.is_self:
            continue
        tn = normalize_text(turn.text)
        if not tn:
            continue
        matched: list[LiveLine] = []
        for ln in live_sorted:
            if ln.id in claimed_live:
                continue
            if ln.speaker is not None and ln.speaker != SELF_LABEL:
                continue
            if abs(ln.epoch - turn.abs_epoch) > window_sec:
                continue
            sim, contain = text_similarity(tn, ln.text)
            ln_norm = normalize_text(ln.text)
            if not ln_norm:
                continue
            # 短实时片段(如 4-8 字)被较长离线句整段吸收，或两句高度相似
            if sim >= 0.48 or (contain >= 0.65 and min(len(tn), len(ln_norm)) >= 4):
                matched.append(ln)

        # 额外检查：多条连续实时行拼接后是否覆盖本离线句（1 离线 vs 多实时切碎场景）
        if not matched:
            win_cands = [
                ln for ln in live_sorted
                if ln.id not in claimed_live
                and (ln.speaker is None or ln.speaker == SELF_LABEL)
                and abs(ln.epoch - turn.abs_epoch) <= window_sec
            ]
            if len(win_cands) >= 2:
                joined = "".join(ln.text for ln in win_cands)
                sim_j, contain_j = text_similarity(tn, joined)
                if sim_j >= 0.55 or contain_j >= 0.72:
                    # 仅认领真正贡献字符的候选实时行
                    contrib = [
                        ln for ln in win_cands
                        if text_similarity(tn, ln.text)[1] >= 0.45
                    ]
                    matched.extend(contrib)

        if matched:
            for ln in matched:
                claimed_live.add(ln.id)
            off_to_lives[turn.id] = matched

    # 2. 反向处理 N:1（多条短离线机主句对应 1 条长实时行）：检查剩余未认领实时行
    extra_shadowed_by_off: dict[str, list[LiveLine]] = {}
    for ln in live_sorted:
        if ln.id in claimed_live:
            continue
        if ln.speaker is not None and ln.speaker != SELF_LABEL:
            continue
        ln_norm = normalize_text(ln.text)
        if len(ln_norm) < 8:
            continue
        near_offs = [
            t for t in off_sorted
            if t.is_self and t.id not in off_to_lives and abs(t.abs_epoch - ln.epoch) <= window_sec
        ]
        if len(near_offs) >= 2:
            joined_off = "".join(t.text for t in near_offs)
            sim_o, contain_o = text_similarity(ln_norm, joined_off)
            if sim_o >= 0.55 or contain_o >= 0.72:
                claimed_live.add(ln.id)
                # 挂到第一条离线句作为审计证据
                extra_shadowed_by_off.setdefault(near_offs[0].id, []).append(ln)

    # 3. 合成统一时间轴条目
    merged: list[MergedEntry] = []
    overlap_merged = 0
    offline_self_added = 0
    offline_other_added = 0

    for turn in off_sorted:
        lives = off_to_lives.get(turn.id, []) + extra_shadowed_by_off.get(turn.id, [])
        if lives:
            overlap_merged += 1
            # 文本优选：若离线句明显更短(被切残)而单条实时句明显更长且完整，优选实时文本，仍保留离线精确秒级时间戳
            best_text = turn.text
            if len(lives) == 1 and turn.id in off_to_lives:
                live_len = len(normalize_text(lives[0].text))
                off_len = len(normalize_text(turn.text))
                if live_len > math.ceil(off_len * 1.25) and live_len - off_len >= 4:
                    best_text = lives[0].text
            merged.append(
                MergedEntry(
                    id=f"m-{turn.id}",
                    abs_epoch=turn.abs_epoch,
                    has_seconds=True,
                    speaker_id=turn.speaker_id,
                    speaker_label=turn.speaker_label,
                    text=best_text,
                    source="merged",
                    shadowed_live_ids=tuple(ln.id for ln in lives),
                    offline_turn_ids=(turn.id,),
                )
            )
        else:
            if turn.is_self:
                offline_self_added += 1
            else:
                offline_other_added += 1
            merged.append(
                MergedEntry(
                    id=f"o-{turn.id}",
                    abs_epoch=turn.abs_epoch,
                    has_seconds=True,
                    speaker_id=turn.speaker_id,
                    speaker_label=turn.speaker_label,
                    text=turn.text,
                    source="offline",
                    offline_turn_ids=(turn.id,),
                )
            )

    live_only_kept = 0
    for ln in live_sorted:
        if ln.id in claimed_live:
            continue
        live_only_kept += 1
        spk_label = ln.speaker or SELF_LABEL
        spk_id = "me" if spk_label == SELF_LABEL else f"live:{spk_label}"
        merged.append(
            MergedEntry(
                id=ln.id,
                abs_epoch=ln.epoch,
                has_seconds=ln.has_seconds,
                speaker_id=spk_id,
                speaker_label=spk_label,
                text=ln.text,
                source="live",
            )
        )

    merged.sort(key=lambda e: (e.abs_epoch, 0 if e.source != "live" else 1))
    stats = MergeStats(
        live_input=len(live_lines),
        offline_input=len(offline_turns),
        overlap_merged=overlap_merged,
        live_only_kept=live_only_kept,
        offline_self_added=offline_self_added,
        offline_other_added=offline_other_added,
    )
    return merged, stats
