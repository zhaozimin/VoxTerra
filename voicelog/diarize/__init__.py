#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 导出 diarize 子包公共接口(models / media_time / align_merge / voiceprint_db / pipeline / writer)
[OUTPUT]: 对外提供离线长音频声纹分离、实时锚点校准与单文件融合的全部核心能力入口
[POS]: voicelog/diarize 领域包入口；与实时引擎 voicelog_menubar.py 物理隔离，供 batch_worker.py 与单元测试导入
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
