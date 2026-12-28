#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖同包 align_merge / media_time / voiceprint_db
[OUTPUT]: 对外转出对时、合并、录音时刻推断与声纹名录的公共名字
[POS]: voicelog/diarize 的包入口，只含轻量的纯逻辑。要加载模型的 pipeline、speaker_model 由使用者自己导入
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from .media_time import TimeResolution, epoch_to_bj, resolve_media_time
from .align_merge import (
    AnchorCalibration,
    LiveLine,
    MergedEntry,
    MergeStats,
    OfflineTurn,
    align_with_live_anchors,
    merge_live_and_offline,
    parse_live_lines,
)
from .voiceprint_db import ContactMatch, VoiceprintDB

__all__ = [
    "AnchorCalibration",
    "ContactMatch",
    "LiveLine",
    "MergeStats",
    "MergedEntry",
    "OfflineTurn",
    "TimeResolution",
    "VoiceprintDB",
    "align_with_live_anchors",
    "epoch_to_bj",
    "merge_live_and_offline",
    "parse_live_lines",
    "resolve_media_time",
]
