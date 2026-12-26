#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 json/os/time/datetime/pathlib；依赖同包 align_merge/media_time/voiceprint_db/pipeline
[OUTPUT]: 对外提供 commit_batch_to_vault / render_day_markdown / rename_speaker_in_session /
          hide_speaker_in_session / recalibrate_file_time / load_session / save_session
[POS]: voicelog/diarize 的单文件合并落盘与原子重写引擎(落实 D3 单文件合并决策)。
       以 .meta/YYYY-MM-DD.session.json 为结构化真相源，幂等渲染工作日志/YYYY-MM-DD.md，
       保留不可变实时原稿快照，并吸收合并后新追加的白天实时行，支持毫秒级改名与 0 秒时间重算。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from .align_merge import (
    AnchorCalibration,
    LiveLine,
    MergedEntry,
    OfflineTurn,
    SELF_LABEL,
    align_with_live_anchors,
    merge_live_and_offline,
    parse_live_lines,
)
from .media_time import BJ_TZ_NAME, epoch_to_bj
from .pipeline import PipelineOutput
from .voiceprint_db import DEFAULT_MODEL_TAG, SELF_SPEAKER_ID, VoiceprintDB

SESSION_SCHEMA = 2


def meta_dir(vault_dir: Path | str) -> Path:
    return Path(vault_dir) / ".meta"


def session_path(vault_dir: Path | str, date_key: str) -> Path:
    return meta_dir(vault_dir) / f"{date_key}.session.json"


def live_backup_path(vault_dir: Path | str, date_key: str) -> Path:
    return meta_dir(vault_dir) / f"{date_key}.live-backup.md"


def day_md_path(vault_dir: Path | str, date_key: str) -> Path:
    return Path(vault_dir) / f"{date_key}.md"


def _atomic_write_text(dest: Path, content: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", dir=dest.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_session(vault_dir: Path | str, date_key: str) -> dict[str, Any] | None:
    sp = session_path(vault_dir, date_key)
    if not sp.is_file():
        return None
    return json.loads(sp.read_text(encoding="utf-8"))


def save_session(vault_dir: Path | str, date_key: str, session: dict[str, Any]) -> Path:
    sp = session_path(vault_dir, date_key)
    session["schema"] = SESSION_SCHEMA
    session["updated_at"] = time.time()
    _atomic_write_text(sp, json.dumps(session, ensure_ascii=False, indent=2))
    return sp


def _live_line_to_dict(ln: LiveLine) -> dict[str, Any]:
    return {
        "id": ln.id,
        "date_key": ln.date_key,
        "epoch": ln.epoch,
        "has_seconds": ln.has_seconds,
        "speaker": ln.speaker,
        "text": ln.text,
        "raw_line": ln.raw_line,
    }


def _dict_to_live_line(d: dict[str, Any]) -> LiveLine:
    return LiveLine(
        id=str(d["id"]),
        date_key=str(d["date_key"]),
        epoch=float(d["epoch"]),
        has_seconds=bool(d.get("has_seconds", False)),
        speaker=d.get("speaker"),
        text=str(d["text"]),
        raw_line=str(d.get("raw_line", "")),
    )


def _turn_to_dict(t: OfflineTurn) -> dict[str, Any]:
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


def _dict_to_turn(d: dict[str, Any], speakers_map: dict[str, dict[str, Any]]) -> OfflineTurn:
    sid = str(d["speaker_id"])
    sp = speakers_map.get(sid) or {}
    label = str(sp.get("label") or d["speaker_label"])
    is_self = bool(sp.get("is_self", d.get("is_self", sid == SELF_SPEAKER_ID)))
    return OfflineTurn(
        id=str(d["id"]),
        file_id=str(d["file_id"]),
        rel_start=float(d["rel_start"]),
        rel_end=float(d["rel_end"]),
        abs_epoch=float(d["abs_epoch"]),
        speaker_id=sid,
        speaker_label=label,
        text=str(d["text"]),
        confidence=float(d.get("confidence", 1.0)),
        is_self=is_self,
    )


def _harvest_live_lines_for_day(vault_dir: Path, date_key: str, tz_name: str, existing_session: dict | None) -> list[LiveLine]:
    """收集某天全部实时言壤行：首次合并前做不可变原稿快照；若合并后白天实时引擎又追加了无标签新行，自动吸收进真相源。"""
    md_file = day_md_path(vault_dir, date_key)
    backup = live_backup_path(vault_dir, date_key)

    if existing_session is None:
        if not md_file.is_file():
            return []
        raw_md = md_file.read_text(encoding="utf-8", errors="ignore")
        if raw_md.strip() and not backup.exists():
            _atomic_write_text(backup, raw_md)
        return parse_live_lines(raw_md, date_key, tz_name=tz_name)

    stored = [_dict_to_live_line(d) for d in existing_session.get("live_lines") or []]
    # 检查实时引擎是否在最近一次合并后又往 YYYY-MM-DD.md 末尾追加了新的无标签实时行(- **HH:MM** ...)
    if md_file.is_file():
        known_rendered = set(existing_session.get("rendered_lines") or [])
        known_raw = {ln.raw_line for ln in stored}
        current_lines = parse_live_lines(md_file.read_text(encoding="utf-8", errors="ignore"), date_key, tz_name=tz_name)
        extra_idx = len(stored)
        for ln in current_lines:
            if ln.raw_line in known_rendered or ln.raw_line in known_raw:
                continue
            # 无 [speaker] 标签且无秒数的行是实时引擎新追加的原话
            if ln.speaker is None and not ln.has_seconds:
                stored.append(
                    LiveLine(
                        id=f"live-{date_key}-ext-{extra_idx}",
                        date_key=date_key,
                        epoch=ln.epoch,
                        has_seconds=False,
                        speaker=None,
                        text=ln.text,
                        raw_line=ln.raw_line,
                    )
                )
                known_raw.add(ln.raw_line)
                extra_idx += 1
    return stored


def format_entry_line(entry: MergedEntry, tz_name: str = BJ_TZ_NAME) -> str:
    """D3 单文件合并统一行格式：- **HH:MM:SS** [说话人] 内容（仅保留实时无秒行则用 HH:MM）。"""
    _, hms, hm = epoch_to_bj(entry.abs_epoch, tz_name=tz_name)
    stamp = hms if entry.has_seconds else hm
    label = entry.speaker_label or SELF_LABEL
    return f"- **{stamp}** [{label}] {entry.text}"


def render_day_markdown(
    session: dict[str, Any],
    *,
    tz_name: str | None = None,
) -> tuple[str, list[str], dict[str, int]]:
    """根据 session 真相源幂等渲染单日完整工作日志 Markdown（含自动去重融合与隐藏说话人过滤）。"""
    tz = tz_name or str(session.get("tz_name") or BJ_TZ_NAME)
    date_key = str(session["date_key"])
    speakers_map: dict[str, dict[str, Any]] = session.get("speakers") or {}

    live_lines = [_dict_to_live_line(d) for d in session.get("live_lines") or []]
    offline_turns: list[OfflineTurn] = []
    for d in session.get("offline_turns") or []:
        sid = str(d["speaker_id"])
        sp = speakers_map.get(sid) or {}
        if sp.get("hidden"):
            continue
        offline_turns.append(_dict_to_turn(d, speakers_map))

    merged, stats = merge_live_and_offline(live_lines, offline_turns)

    rendered_lines = [format_entry_line(e, tz_name=tz) for e in merged]
    header = f"# {date_key} 语音日志\n\n"
    body = ("\n".join(rendered_lines) + "\n") if rendered_lines else ""
    stats_dict = {
        "live_input": stats.live_input,
        "offline_input": stats.offline_input,
        "overlap_merged": stats.overlap_merged,
        "live_only_kept": stats.live_only_kept,
        "offline_self_added": stats.offline_self_added,
        "offline_other_added": stats.offline_other_added,
        "total_rendered": len(rendered_lines),
    }
    return header + body, rendered_lines, stats_dict


def _candidate_live_lines_for_file(
    vault_dir: Path,
    start_epoch: float,
    duration_sec: float,
    tz_name: str,
    scan_days_radius: int = 2,
) -> list[LiveLine]:
    """围绕文件估算起始/结束日期(外扩 ±scan_days_radius 天)收集白天实时日志，供跨日/时钟错偏锚点锁定。"""
    tz = ZoneInfo(tz_name or BJ_TZ_NAME)
    d_start = dt.datetime.fromtimestamp(start_epoch, tz=tz).date()
    d_end = dt.datetime.fromtimestamp(start_epoch + max(0.0, duration_sec), tz=tz).date()

    # 若设备时钟重置到 2020 年等极端年份，额外纳入最近 3 天(按当前北京时间)的实时日志兜底搜锚点
    candidate_dates: set[dt.date] = set()
    cur = d_start - dt.timedelta(days=scan_days_radius)
    while cur <= d_end + dt.timedelta(days=scan_days_radius):
        candidate_dates.add(cur)
        cur += dt.timedelta(days=1)

    today_bj = dt.datetime.now(tz).date()
    if abs((today_bj - d_start).days) > 7:
        for delta in range(0, 4):
            candidate_dates.add(today_bj - dt.timedelta(days=delta))

    all_live: list[LiveLine] = []
    for d in sorted(candidate_dates):
        dk = d.strftime("%Y-%m-%d")
        existing = load_session(vault_dir, dk)
        if existing is not None:
            all_live.extend(_dict_to_live_line(x) for x in existing.get("live_lines") or [])
        else:
            p = day_md_path(vault_dir, dk)
            if p.is_file():
                all_live.extend(parse_live_lines(p.read_text(encoding="utf-8", errors="ignore"), dk, tz_name=tz_name))
    return all_live


def commit_batch_to_vault(
    output: PipelineOutput,
    vault_dir: Path | str,
    *,
    tz_name: str = BJ_TZ_NAME,
    use_live_anchor: bool = True,
    file_time_overrides: dict[str, float] | None = None,
) -> dict[str, Any]:
    """把离线批处理产出执行「实时锚点时钟锁定 → 跨午夜按自然日拆分 → 单文件智能融合」并原子落盘。"""
    vdir = Path(vault_dir)
    vdir.mkdir(parents=True, exist_ok=True)
    meta_dir(vdir).mkdir(parents=True, exist_ok=True)

    # 1. 按文件执行实时锚点时钟锁定（除非用户已显式手动覆盖该文件起始时间）
    calibrations: dict[str, AnchorCalibration] = {}
    file_start_map: dict[str, float] = {}
    file_meta_map: dict[str, dict[str, Any]] = {}

    turns_by_file: dict[str, list[OfflineTurn]] = {}
    for t in output.turns:
        turns_by_file.setdefault(t.file_id, []).append(t)

    for fs in output.files:
        fid = fs.file_id
        init_start = fs.time_resolution.start_epoch
        manual_override = bool(
            file_time_overrides and (fs.source_path in file_time_overrides or fid in file_time_overrides)
        )
        if use_live_anchor and not manual_override and turns_by_file.get(fid):
            cand_live = _candidate_live_lines_for_file(vdir, init_start, fs.raw_duration_sec, tz_name)
            cal = align_with_live_anchors(turns_by_file[fid], cand_live, init_start)
        else:
            cal = AnchorCalibration(locked=False, offset_sec=0.0, reason="已跳过实时锚点锁定")

        calibrations[fid] = cal
        eff_start = (init_start + cal.offset_sec) if cal.locked else init_start
        file_start_map[fid] = eff_start
        file_meta_map[fid] = {
            "file_id": fid,
            "source_path": fs.source_path,
            "raw_duration_sec": fs.raw_duration_sec,
            "speech_duration_sec": fs.speech_duration_sec,
            "initial_start_epoch": init_start,
            "effective_start_epoch": eff_start,
            "time_source": "live_anchor" if cal.locked else fs.time_resolution.source,
            "time_confidence": "high" if cal.locked else fs.time_resolution.confidence,
            "time_warning": fs.time_resolution.warning,
            "anchor_calibration": {
                "locked": cal.locked,
                "offset_sec": cal.offset_sec,
                "drift_rate": cal.drift_rate,
                "inlier_count": cal.inlier_count,
                "median_residual_sec": cal.median_residual_sec,
                "reason": cal.reason,
            },
            "imported_at": time.time(),
            "source_deleted": False,
        }

    # 2. 用校准后的精确北京时间把所有句段按北京自然日分桶(天然支持跨午夜拆日)
    turns_by_day: dict[str, list[OfflineTurn]] = {}
    for t in output.turns:
        fid = t.file_id
        cal = calibrations[fid]
        init_start = file_meta_map[fid]["initial_start_epoch"]
        abs_ep = cal.map_epoch(init_start, t.rel_start) if cal.locked else (init_start + t.rel_start)
        dk, _, _ = epoch_to_bj(abs_ep, tz_name=tz_name)
        updated_turn = OfflineTurn(
            id=t.id,
            file_id=t.file_id,
            rel_start=t.rel_start,
            rel_end=t.rel_end,
            abs_epoch=abs_ep,
            speaker_id=t.speaker_id,
            speaker_label=t.speaker_label,
            text=t.text,
            confidence=t.confidence,
            is_self=t.is_self,
        )
        turns_by_day.setdefault(dk, []).append(updated_turn)

    # 3. 逐自然日与现有 session & 白天实时日志幂等合并并原子落盘
    written_days: dict[str, dict[str, Any]] = {}
    for dk, day_turns in sorted(turns_by_day.items()):
        existing = load_session(vdir, dk)
        live_lines = _harvest_live_lines_for_day(vdir, dk, tz_name, existing)

        day_file_ids = {t.file_id for t in day_turns}
        # 若此前已导入过其他文件，保留它们；若是同一 file_id 重跑，替换旧副本保持幂等
        prev_turns = [
            d for d in (existing.get("offline_turns") if existing else [])
            if str(d.get("file_id")) not in day_file_ids
        ]
        prev_files = dict(existing.get("files") or {}) if existing else {}
        for fid in day_file_ids:
            prev_files[fid] = file_meta_map[fid]

        prev_speakers = dict(existing.get("speakers") or {}) if existing else {}
        for t in day_turns:
            sid = t.speaker_id
            cm = output.clusters.get(sid) or {}
            prev = prev_speakers.get(sid) or {}
            prev_speakers[sid] = {
                "speaker_id": sid,
                "label": prev.get("label") or cm.get("label") or t.speaker_label,
                "is_self": bool(prev.get("is_self", cm.get("is_self", t.is_self))),
                "hidden": bool(prev.get("hidden", False)),
                "turn_count": int(cm.get("turn_count", 0)),
                "duration_sec": float(cm.get("duration_sec", 0.0)),
                "clips": cm.get("clips") or prev.get("clips") or [],
                "centroid": cm.get("centroid") or prev.get("centroid") or [],
            }

        prev_embs = dict(existing.get("turn_embeddings") or {}) if existing else {}
        for t in day_turns:
            if t.id in output.turn_embeddings:
                prev_embs[t.id] = output.turn_embeddings[t.id]

        session: dict[str, Any] = {
            "schema": SESSION_SCHEMA,
            "date_key": dk,
            "tz_name": tz_name,
            "files": prev_files,
            "speakers": prev_speakers,
            "live_lines": [_live_line_to_dict(ln) for ln in live_lines],
            "offline_turns": prev_turns + [_turn_to_dict(t) for t in day_turns],
            "turn_embeddings": prev_embs,
        }

        md_text, rendered_lines, stats = render_day_markdown(session, tz_name=tz_name)
        session["rendered_lines"] = rendered_lines
        session["merge_stats"] = stats

        sp = save_session(vdir, dk, session)
        mp = day_md_path(vdir, dk)
        _atomic_write_text(mp, md_text)

        written_days[dk] = {
            "md_path": str(mp),
            "session_path": str(sp),
            "merge_stats": stats,
            "speakers": {
                sid: {"label": info["label"], "turn_count": info["turn_count"], "clips": len(info["clips"])}
                for sid, info in prev_speakers.items()
            },
        }

    return {
        "days": written_days,
        "calibrations": {
            fid: {
                "locked": c.locked,
                "offset_sec": c.offset_sec,
                "inlier_count": c.inlier_count,
                "reason": c.reason,
            }
            for fid, c in calibrations.items()
        },
    }


def rename_speaker_in_session(
    vault_dir: Path | str,
    date_key: str,
    old_speaker_id: str,
    new_name: str,
    *,
    voiceprint_db: VoiceprintDB | None = None,
    enroll_to_db: bool = True,
    mark_as_self: bool = False,
) -> dict[str, Any]:
    """将某天的未知说话人(如 cluster:A)命名为真实姓名(如 老王)，同步入库声纹并原子重渲染 YYYY-MM-DD.md。"""
    vdir = Path(vault_dir)
    session = load_session(vdir, date_key)
    if session is None:
        raise FileNotFoundError(f"未找到 {date_key} 的离线会话索引：{session_path(vdir, date_key)}")

    clean_name = new_name.strip()
    if not clean_name:
        raise ValueError("新名称不能为空")

    speakers = session.get("speakers") or {}
    if old_speaker_id not in speakers:
        raise KeyError(f"会话 {date_key} 中不存在说话人 {old_speaker_id}")

    old_info = speakers[old_speaker_id]
    embs_map = session.get("turn_embeddings") or {}

    # 收集该说话人的高质量样本向量用于声纹入库
    sample_vecs: list[np.ndarray] = []
    for td in session.get("offline_turns") or []:
        if str(td.get("speaker_id")) == old_speaker_id and td["id"] in embs_map:
            sample_vecs.append(np.asarray(embs_map[td["id"]], dtype=np.float32))
    if not sample_vecs and old_info.get("centroid"):
        sample_vecs.append(np.asarray(old_info["centroid"], dtype=np.float32))

    is_self_target = mark_as_self or clean_name == SELF_LABEL
    new_sid = SELF_SPEAKER_ID if is_self_target else old_speaker_id

    enrolled_samples = 0
    if enroll_to_db and voiceprint_db is not None and sample_vecs:
        if is_self_target:
            new_sid = voiceprint_db.enroll_self(
                sample_vecs[:10], name=SELF_LABEL, model_tag=DEFAULT_MODEL_TAG, source_date=date_key
            )
        else:
            new_sid = voiceprint_db.upsert_speaker(clean_name, role="contact")
            enrolled_samples = voiceprint_db.add_samples(
                new_sid, sample_vecs[:10], model_tag=DEFAULT_MODEL_TAG, source_date=date_key
            )

    # 更新 session 内全部句段与说话人表
    for td in session.get("offline_turns") or []:
        if str(td.get("speaker_id")) == old_speaker_id:
            td["speaker_id"] = new_sid
            td["speaker_label"] = SELF_LABEL if is_self_target else clean_name
            td["is_self"] = is_self_target

    if new_sid != old_speaker_id:
        del speakers[old_speaker_id]
    target_prev = speakers.get(new_sid) or {}
    merged_clips = list(target_prev.get("clips") or []) + list(old_info.get("clips") or [])
    speakers[new_sid] = {
        "speaker_id": new_sid,
        "label": SELF_LABEL if is_self_target else clean_name,
        "is_self": is_self_target,
        "hidden": False,
        "turn_count": sum(1 for td in session.get("offline_turns") or [] if td["speaker_id"] == new_sid),
        "duration_sec": round(float(target_prev.get("duration_sec", 0.0)) + float(old_info.get("duration_sec", 0.0)), 2),
        "clips": merged_clips[:6],
        "centroid": old_info.get("centroid") or target_prev.get("centroid") or [],
    }
    session["speakers"] = speakers

    # 重渲染前吸收可能新追加的白天实时行
    live_lines = _harvest_live_lines_for_day(vdir, date_key, str(session.get("tz_name") or BJ_TZ_NAME), session)
    session["live_lines"] = [_live_line_to_dict(ln) for ln in live_lines]

    md_text, rendered_lines, stats = render_day_markdown(session)
    session["rendered_lines"] = rendered_lines
    session["merge_stats"] = stats
    save_session(vdir, date_key, session)
    _atomic_write_text(day_md_path(vdir, date_key), md_text)

    return {
        "date_key": date_key,
        "old_speaker_id": old_speaker_id,
        "new_speaker_id": new_sid,
        "new_label": speakers[new_sid]["label"],
        "enrolled_samples": enrolled_samples,
        "merge_stats": stats,
    }


def hide_speaker_in_session(
    vault_dir: Path | str,
    date_key: str,
    speaker_id: str,
    *,
    hidden: bool = True,
) -> dict[str, Any]:
    """将路人/外放视频说话人设为隐藏或恢复显示，并原子重渲染工作日志。"""
    vdir = Path(vault_dir)
    session = load_session(vdir, date_key)
    if session is None:
        raise FileNotFoundError(f"未找到 {date_key} 的离线会话索引")
    speakers = session.get("speakers") or {}
    if speaker_id not in speakers:
        raise KeyError(f"未找到说话人 {speaker_id}")
    speakers[speaker_id]["hidden"] = bool(hidden)
    md_text, rendered_lines, stats = render_day_markdown(session)
    session["rendered_lines"] = rendered_lines
    session["merge_stats"] = stats
    save_session(vdir, date_key, session)
    _atomic_write_text(day_md_path(vdir, date_key), md_text)
    return {"date_key": date_key, "speaker_id": speaker_id, "hidden": hidden, "merge_stats": stats}


def recalibrate_file_time(
    vault_dir: Path | str,
    date_key: str,
    file_id: str,
    new_start_epoch: float,
) -> dict[str, Any]:
    """0 秒无重算时间戳校准：调整某文件真实北京起始时刻并原子重渲染(若跨午夜自动迁移到新自然日)。"""
    vdir = Path(vault_dir)
    session = load_session(vdir, date_key)
    if session is None:
        raise FileNotFoundError(f"未找到 {date_key} 的离线会话索引")
    tz = str(session.get("tz_name") or BJ_TZ_NAME)
    files = session.get("files") or {}
    if file_id not in files:
        raise KeyError(f"会话 {date_key} 中不存在文件 {file_id}")

    files[file_id]["effective_start_epoch"] = float(new_start_epoch)
    files[file_id]["time_source"] = "manual"
    files[file_id]["time_confidence"] = "high"

    kept_here: list[dict[str, Any]] = []
    migrated: dict[str, list[dict[str, Any]]] = {}
    for td in session.get("offline_turns") or []:
        if str(td.get("file_id")) != file_id:
            kept_here.append(td)
            continue
        new_ep = float(new_start_epoch) + float(td["rel_start"])
        td["abs_epoch"] = new_ep
        target_dk, _, _ = epoch_to_bj(new_ep, tz_name=tz)
        if target_dk == date_key:
            kept_here.append(td)
        else:
            migrated.setdefault(target_dk, []).append(td)

    session["offline_turns"] = kept_here
    md_text, rendered_lines, stats = render_day_markdown(session, tz_name=tz)
    session["rendered_lines"] = rendered_lines
    session["merge_stats"] = stats
    save_session(vdir, date_key, session)
    _atomic_write_text(day_md_path(vdir, date_key), md_text)

    affected_days = [date_key]
    for target_dk, moved_turns in migrated.items():
        dst = load_session(vdir, target_dk)
        live_lines = _harvest_live_lines_for_day(vdir, target_dk, tz, dst)
        if dst is None:
            dst = {
                "schema": SESSION_SCHEMA,
                "date_key": target_dk,
                "tz_name": tz,
                "files": {},
                "speakers": {},
                "live_lines": [_live_line_to_dict(ln) for ln in live_lines],
                "offline_turns": [],
                "turn_embeddings": {},
            }
        else:
            dst["live_lines"] = [_live_line_to_dict(ln) for ln in live_lines]
        dst["files"][file_id] = files[file_id]
        for td in moved_turns:
            sid = str(td["speaker_id"])
            if sid in (session.get("speakers") or {}) and sid not in dst["speakers"]:
                dst["speakers"][sid] = session["speakers"][sid]
            if td["id"] in (session.get("turn_embeddings") or {}):
                dst["turn_embeddings"][td["id"]] = session["turn_embeddings"][td["id"]]
        dst["offline_turns"] = [
            d for d in dst.get("offline_turns") or [] if str(d.get("file_id")) != file_id
        ] + moved_turns
        m_text, m_lines, m_stats = render_day_markdown(dst, tz_name=tz)
        dst["rendered_lines"] = m_lines
        dst["merge_stats"] = m_stats
        save_session(vdir, target_dk, dst)
        _atomic_write_text(day_md_path(vdir, target_dk), m_text)
        affected_days.append(target_dk)

    return {"file_id": file_id, "new_start_epoch": float(new_start_epoch), "affected_days": affected_days}
