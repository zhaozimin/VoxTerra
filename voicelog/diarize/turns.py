#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 numpy；依赖同包 audio_io 的 SR / rms_dbfs / quietest_moment
[OUTPUT]: 对外提供 compact_speech_regions / map_compact_to_original / merge_pieces / split_long
[POS]: voicelog/diarize 的句段几何。只做时间区间的换算：把有人声的片段拼紧供模型切分说话人，
       再把结果映射回录音时间轴，合成长短合适、可以单独转写的句段。不碰模型，不碰文件。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import numpy as np

from .audio_io import SR, quietest_moment, rms_dbfs

MIN_PIECE_SEC = 0.15


def compact_speech_regions(
    wav: np.ndarray,
    speech_regions: list[tuple[int, int]],
    *,
    sr: int = SR,
    gap_sec: float = 0.6,
    min_rms: float = -52.0,
) -> tuple[np.ndarray, list[dict[str, float]]]:
    """把有人声的区间(采样序号)拼成一段紧凑波形，返回 (紧凑波形, 映射表)。
    映射表每项记录 compact_start/compact_end 对应的 orig_start/orig_end(秒)。"""
    if not speech_regions or wav.size == 0:
        return np.zeros(0, dtype=np.float32), []
    gap = np.zeros(int(gap_sec * sr), dtype=np.float32)
    pieces: list[np.ndarray] = []
    mapping: list[dict[str, float]] = []
    cursor = 0
    for s, e in speech_regions:
        start = max(0, min(int(s), wav.size))
        end = max(start, min(int(e), wav.size))
        seg = wav[start:end]
        if seg.size < int(MIN_PIECE_SEC * sr) or rms_dbfs(seg) < min_rms:
            continue
        if pieces and gap.size > 0:
            pieces.append(gap)
            cursor += gap.size
        pieces.append(seg)
        mapping.append(
            {
                "compact_start": cursor / sr,
                "compact_end": (cursor + seg.size) / sr,
                "orig_start": start / sr,
                "orig_end": end / sr,
            }
        )
        cursor += seg.size
    if not pieces:
        return np.zeros(0, dtype=np.float32), []
    return np.concatenate(pieces).astype(np.float32, copy=False), mapping


def map_compact_to_original(
    c_start: float, c_end: float, mapping: list[dict[str, float]]
) -> list[tuple[float, float]]:
    """紧凑波形上的一段 → 原时间轴上的一段或几段(中间隔着静音时逐段拆开，不会横跨几十分钟空白)。"""
    out: list[tuple[float, float]] = []
    for item in mapping:
        lo = max(c_start, item["compact_start"])
        hi = min(c_end, item["compact_end"])
        if hi - lo >= MIN_PIECE_SEC:
            shift = item["orig_start"] - item["compact_start"]
            out.append((lo + shift, hi + shift))
    return out


def merge_pieces(
    pieces: list[tuple[float, float, int]], *, max_gap_sec: float = 0.6, max_turn_sec: float = 28.0
) -> list[tuple[float, float, int]]:
    """同一个人紧挨着的碎片 (开始, 结束, 窗内说话人编号) 合成一句，合成后不超过 max_turn_sec。"""
    merged: list[tuple[float, float, int]] = []
    for start, end, who in sorted(pieces):
        if merged:
            m_start, m_end, m_who = merged[-1]
            if m_who == who and start - m_end <= max_gap_sec and end - m_start <= max_turn_sec:
                merged[-1] = (m_start, max(m_end, end), who)
                continue
        merged.append((start, end, who))
    return merged


def split_long(
    turn: tuple[float, float, int], wav: np.ndarray, origin_sec: float, *, max_turn_sec: float = 28.0
) -> list[tuple[float, float, int]]:
    """一口气说了很久、中间没有停顿的句段，在后半段最安静处切开，直到每段不超过 max_turn_sec。
    识别模型一次只认得约 30 秒，超出的部分会被丢掉或识别变差。wav 从录音的第 origin_sec 秒开始。"""
    start, end, who = turn
    out = []
    while end - start > max_turn_sec:
        lo = int((start + 0.5 * max_turn_sec - origin_sec) * SR)
        hi = int((start + max_turn_sec - origin_sec) * SR)
        cut = origin_sec + (lo + quietest_moment(wav[lo:hi])) / SR
        out.append((start, cut, who))
        start = cut
    out.append((start, end, who))
    return out
