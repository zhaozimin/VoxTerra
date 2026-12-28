#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 datetime/zoneinfo/re/json/subprocess/os/pathlib；优先使用内嵌 PyAV(av) 读取 MP4/MP3/M4A 容器元数据，系统 ffprobe 仅作兜底
[OUTPUT]: 对外提供 TimeResolution、parse_filename_time / probe_media_metadata / resolve_media_time / epoch_to_bj / local_zone_name
[POS]: voicelog/diarize 的「四级真实北京时间推断器」，解决录音笔时钟漂移、FAT32 mtime 为结束时间、UTC 偏移及跨午夜拆日问题
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

BJ_TZ_NAME = "Asia/Shanghai"
_MIN_VALID_YEAR = 2020
_MAX_VALID_YEAR = 2099
_FUTURE_GRACE_SEC = 600.0
_VERIFY_TOLERANCE_SEC = 90.0

# 通用设备文件名时间戳匹配规则（按精确度从高到低）
_DEFAULT_FILENAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    # 2026-12-25_08-30-15 / 2026_12_25 08.30.15 / DJI_01_2026-12-25_08-30-15
    re.compile(
        r"(?<!\d)(20\d{2})[-_./]?(\d{2})[-_./]?(\d{2})[\s_T\-]+(\d{2})[-_.:]?(\d{2})[-_.:]?(\d{2})(?!\d)"
    ),
    # 紧贴 14 位数字：REC20261225083015 / DJI_20261225083015_0001
    re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(?!\d)"),
    # 两位年份常见录音笔格式（Sony / Olympus / 讯飞等）：261225_083015 / R261225-083015
    re.compile(r"(?<!\d)(\d{2})(\d{2})(\d{2})[_T\-](\d{2})[-_.:]?(\d{2})[-_.:]?(\d{2})(?!\d)"),
)


@dataclass(frozen=True)
class TimeResolution:
    """单个音频文件的时间真值推断结论。"""
    start_epoch: float
    duration_sec: float
    source: str
    confidence: str
    warning: str = ""
    raw_candidates: dict[str, Any] = field(default_factory=dict)


def _zone(tz_name: str) -> ZoneInfo:
    return ZoneInfo(tz_name or BJ_TZ_NAME)


def local_zone_name() -> str:
    """系统当前时区的 IANA 名(如 Asia/Shanghai)；取不到时用北京时间。"""
    try:
        return ZoneInfo(os.path.realpath("/etc/localtime").split("/zoneinfo/", 1)[1]).key
    except (IndexError, KeyError, ValueError, OSError):
        return BJ_TZ_NAME


def epoch_to_bj(epoch: float, tz_name: str = BJ_TZ_NAME) -> tuple[str, str, str]:
    """将 UTC epoch 转为目标时区(默认北京时间)的 (YYYY-MM-DD, HH:MM:SS, HH:MM)。"""
    d = dt.datetime.fromtimestamp(epoch, tz=_zone(tz_name))
    return d.strftime("%Y-%m-%d"), d.strftime("%H:%M:%S"), d.strftime("%H:%M")


def parse_filename_time(
    filename: str,
    tz_name: str = BJ_TZ_NAME,
    custom_patterns: list[str] | None = None,
) -> float | None:
    """P1：从文件名提取本地录制开始时刻并返回 UTC epoch；不合法日历自动跳过。"""
    stem = Path(filename).stem
    patterns: list[re.Pattern[str]] = []
    for raw in custom_patterns or []:
        try:
            patterns.append(re.compile(raw))
        except re.error:
            continue
    patterns.extend(_DEFAULT_FILENAME_PATTERNS)

    tz = _zone(tz_name)
    for pat in patterns:
        m = pat.search(stem)
        if not m or len(m.groups()) < 6:
            continue
        try:
            y, mo, day, hh, mm, ss = (int(g) for g in m.groups()[:6])
            if y < 100:
                y += 2000
            if not (_MIN_VALID_YEAR <= y <= _MAX_VALID_YEAR):
                continue
            parsed = dt.datetime(y, mo, day, hh, mm, ss, tzinfo=tz)
            return parsed.timestamp()
        except ValueError:
            continue
    return None


def _parse_iso_timestamp(raw: str, default_tz: ZoneInfo) -> tuple[float | None, bool]:
    """解析容器 creation_time/TDRC 字符串，返回 (epoch, has_explicit_tz)。"""
    s = (raw or "").strip()
    if not s:
        return None, False
    # 只有年份或日期、没有几点几分的，不能当作开始时刻(否则整段录音会被放到当天零点)
    if not re.match(r"\d{4}-?\d{2}-?\d{2}[T ]\d{2}:?\d{2}", s):
        return None, False
    # 兼容 "2026-12-25 08:30:15" / "2026-12-25T00:30:15.000000Z" / "+0800"
    fixed = s.replace("Z", "+00:00")
    fixed = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", fixed)
    try:
        parsed = dt.datetime.fromisoformat(fixed)
    except ValueError:
        return None, False
    if not (_MIN_VALID_YEAR <= parsed.year <= _MAX_VALID_YEAR):
        return None, False
    if parsed.tzinfo is not None:
        return parsed.timestamp(), True
    return parsed.replace(tzinfo=default_tz).timestamp(), False


def probe_media_metadata(path: Path | str) -> dict[str, Any]:
    """P2：优先通过内嵌 PyAV(libavformat) 提取媒体时长与容器创建时间，无需外部 ffprobe；缺失时回退 ffprobe。"""
    try:
        import av

        with av.open(str(path)) as container:
            tags = dict(container.metadata or {})
            for stream in container.streams:
                for k, v in (stream.metadata or {}).items():
                    tags.setdefault(k, v)
            lower_tags = {k.lower(): str(v) for k, v in tags.items() if v is not None}

            duration = None
            if container.duration is not None and container.duration > 0:
                duration = float(container.duration) / float(av.time_base)
            else:
                for stream in container.streams:
                    if stream.type == "audio" and stream.duration is not None and stream.time_base is not None:
                        d = float(stream.duration * stream.time_base)
                        if d > 0:
                            duration = d
                            break

            creation_raw = (
                lower_tags.get("creation_time")
                or lower_tags.get("com.apple.quicktime.creationdate")
                or lower_tags.get("tdrc")
                or lower_tags.get("date")
                or ""
            )
            return {
                "duration_sec": duration,
                "creation_raw": creation_raw,
                "tags": lower_tags,
            }
    except Exception:
        pass

    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return {}
    cmd = [
        ffprobe,
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=20)
        data = json.loads(out.decode("utf-8", errors="ignore"))
    except Exception:
        return {}

    fmt = data.get("format") or {}
    tags = dict(fmt.get("tags") or {})
    for stream in data.get("streams") or []:
        for k, v in (stream.get("tags") or {}).items():
            tags.setdefault(k, v)
    lower_tags = {k.lower(): str(v) for k, v in tags.items() if v is not None}

    duration = None
    try:
        if fmt.get("duration") is not None:
            duration = float(fmt["duration"])
    except (TypeError, ValueError):
        duration = None

    creation_raw = (
        lower_tags.get("creation_time")
        or lower_tags.get("com.apple.quicktime.creationdate")
        or lower_tags.get("tdrc")
        or lower_tags.get("date")
        or ""
    )
    return {
        "duration_sec": duration,
        "creation_raw": creation_raw,
        "tags": lower_tags,
    }


def resolve_media_time(
    path: Path | str,
    *,
    duration_sec: float | None = None,
    tz_name: str = BJ_TZ_NAME,
    custom_patterns: list[str] | None = None,
    now_epoch: float | None = None,
    probe_fn=probe_media_metadata,
    stat_result: os.stat_result | None = None,
) -> TimeResolution:
    """四级真实北京时间推断：P1 文件名 > P2 容器元数据 > P3 文件系统交叉验真 > P4 异常预警。"""
    p = Path(path)
    tz = _zone(tz_name)
    now_ts = float(now_epoch) if now_epoch is not None else dt.datetime.now(dt.timezone.utc).timestamp()

    meta = probe_fn(p) if probe_fn else {}
    dur = float(duration_sec) if duration_sec is not None else float(meta.get("duration_sec") or 0.0)

    st = stat_result
    if st is None and p.exists():
        st = p.stat()
    mtime = float(st.st_mtime) if st is not None else None
    birthtime = float(getattr(st, "st_birthtime", 0.0) or 0.0) if st is not None else 0.0
    if birthtime <= 0:
        birthtime = None

    p1_epoch = parse_filename_time(p.name, tz_name=tz_name, custom_patterns=custom_patterns)
    p2_epoch, p2_has_tz = _parse_iso_timestamp(str(meta.get("creation_raw") or ""), tz)
    mtime_start = (mtime - dur) if (mtime is not None and dur > 0) else mtime

    # 某些录音笔把本地时间写进 creation_time 却标成 UTC，整整差出一个时区。文件修改时间能佐证时，按本地时间理解
    p2_tz_note = ""
    if p2_epoch is not None and p2_has_tz and mtime_start is not None:
        tz_offset = dt.datetime.fromtimestamp(p2_epoch, tz=tz).utcoffset()
        offset_sec = tz_offset.total_seconds() if tz_offset else 0.0
        if offset_sec and abs((p2_epoch - offset_sec) - mtime_start) < _VERIFY_TOLERANCE_SEC and abs(p2_epoch - mtime_start) > 3600:
            p2_epoch -= offset_sec
            p2_tz_note = "录音笔把本地时间误标成了 UTC，已按文件修改时间核对并改正"

    candidates = {
        "filename_epoch": p1_epoch,
        "ffprobe_epoch": p2_epoch,
        "birthtime_epoch": birthtime,
        "mtime_minus_duration_epoch": mtime_start,
        "mtime_epoch": mtime,
        "duration_sec": dur,
    }

    warnings: list[str] = []
    if p1_epoch is not None:
        start_epoch = p1_epoch
        source, confidence = "filename", "high"
        if p2_epoch is not None and abs(p1_epoch - p2_epoch) > 120.0:
            diff_min = round((p2_epoch - p1_epoch) / 60.0, 1)
            warnings.append(f"文件名与容器时间相差 {diff_min:+.1f} 分钟，已优先采用文件名时间")
    elif p2_epoch is not None:
        start_epoch = p2_epoch
        source = "ffprobe"
        confidence = "medium" if p2_tz_note else "high"
        if p2_tz_note:
            warnings.append(p2_tz_note)
    elif birthtime is not None and mtime_start is not None and dur > 0 and abs(mtime_start - birthtime) <= _VERIFY_TOLERANCE_SEC:
        # 黄金交叉验真：birthtime 与 (mtime - duration) 一致，证明 mtime 为结束时刻、birthtime 为真实开始时刻
        start_epoch = birthtime
        source, confidence = "birthtime_verified", "high"
    elif mtime_start is not None:
        start_epoch = mtime_start
        source, confidence = "mtime_minus_duration", "medium"
        warnings.append("无文件名/容器时间，已按「文件修改时间 − 音频时长」反推开始时刻，建议结合实时锚点校准")
    elif birthtime is not None:
        start_epoch = birthtime
        source, confidence = "birthtime", "low"
        warnings.append("仅获取到文件创建时间，请核对真实北京起始时刻")
    else:
        start_epoch = now_ts - dur
        source, confidence = "fallback_now", "low"
        warnings.append("无法读取任何时间元数据，暂按当前时间反推，请务必校准起始时刻")

    # P4 异常门禁：年份过旧或超前未来
    dt_bj = dt.datetime.fromtimestamp(start_epoch, tz=tz)
    if dt_bj.year < 2022:
        warnings.append(f"起始年份异常({dt_bj.year})，录音笔时钟可能重置，需锚点或手动校准")
        confidence = "low"
    elif start_epoch > now_ts + _FUTURE_GRACE_SEC:
        warnings.append("起始时间超前当前北京时间，设备时区或时钟有误")
        confidence = "low"

    return TimeResolution(
        start_epoch=start_epoch,
        duration_sec=dur,
        source=source,
        confidence=confidence,
        warning="；".join(warnings),
        raw_candidates=candidates,
    )
