#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 contextlib/datetime/time/pathlib/zoneinfo；依赖同包 session_store(档案存取)、note_sync(笔记 ⇄ 档案)、
         align_merge(锚点锁定)、pipeline 的结果类型、voiceprint_db；依赖上级 storage / day_note(原子写、同一把笔记锁)
[OUTPUT]: 对外提供 commit_batch_to_vault / rename_speaker_in_session / hide_speaker_in_session / recalibrate_file_time /
          sentences_on_disk / mark_source_deleted，并转出 session_store 的路径与读写函数
[POS]: voicelog/diarize 的写回层。每一次改动都走同一条通道 _rewrite_day：先收下笔记上的人工改动与新增实时行，
       再改档案，再渲染落盘并读回核对；期间持有与实时引擎共用的笔记锁。跨天的操作先写新的一天，再清旧的一天。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import contextlib
import datetime as dt
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

from .align_merge import AnchorCalibration, LiveLine, OfflineTurn, SELF_LABEL, align_with_live_anchors
from .media_time import BJ_TZ_NAME, epoch_to_bj
from .note_sync import (
    absorb,
    assign_speaker,
    compose,
    live_from_dict,
    refresh_speakers,
    render,
    split_note,
    turn_to_dict,
)
from .pipeline import FilePipelineSummary, PipelineOutput
from .session_store import (
    day_md_path,
    days_with_file,
    decode_vec,
    encode_vec,
    live_backup_path,
    load_session,
    meta_dir,
    new_session,
    previous_note_path,
    save_session,
    session_path,
    settle_session,
    stage_session,
)
from .voiceprint_db import DEFAULT_MODEL_TAG, SELF_SPEAKER_ID, VoiceprintDB, index_to_letters, normalize_embedding

_VOICELOG_DIR = str(Path(__file__).resolve().parent.parent)
if _VOICELOG_DIR not in sys.path:
    sys.path.insert(0, _VOICELOG_DIR)
from day_note import clean_label, note_lock, note_title  # noqa: E402
from storage import atomic_write_text, volume_ready  # noqa: E402

__all__ = [
    "commit_batch_to_vault", "rename_speaker_in_session", "hide_speaker_in_session", "recalibrate_file_time",
    "sentences_on_disk", "mark_source_deleted", "day_md_path", "days_with_file", "live_backup_path", "load_session", "meta_dir",
    "previous_note_path", "save_session", "session_path",
]

AMBIENT_ID = "ambient"
SAME_PERSON_COSINE = 0.70       # 两批录音的说话人质心至少这么像，才认作同一个人
SAMPLES_PER_SPEAKER = 12        # 每个文件每个说话人留几条最长句的声纹，命名入库时用
CLIPS_PER_SPEAKER = 6


# ---------------------------------------------------------------------------
#  改写一天的唯一通道
# ---------------------------------------------------------------------------
def _require_volume(vdir: Path) -> None:
    if not volume_ready(vdir):
        raise RuntimeError(f"日志所在的磁盘没有连接：{vdir}")


@contextlib.contextmanager
def _exclusive(vdir: Path) -> Iterator[None]:
    """独占全部日期的笔记。实时引擎追加一行也要拿同一把锁，两边不会互相覆盖；锁内只做改写，不做耗时计算。"""
    _require_volume(vdir)
    with note_lock(timeout=60.0) as locked:
        if not locked:
            raise RuntimeError("笔记正被另一个任务占用，请稍后再试")
        yield


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except UnicodeDecodeError as e:
        raise RuntimeError(f"{path.name} 里有无法识别的字符，为避免损坏已停止改写") from e


def _rewrite_day(vdir: Path, date_key: str, tz_name: str, change: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """改写一天(调用方须已在 _exclusive 内)，返回写好的档案。change 直接修改传入的档案；
    编辑器恰好在此期间保存了笔记时，从头重来一次，所以 change 必须能重复执行。"""
    note = day_md_path(vdir, date_key)
    for _ in range(5):
        before = _read_text(note)
        settle_session(vdir, date_key, before)
        stored = load_session(vdir, date_key)
        session = stored or new_session(date_key, tz_name)
        head, rows = split_note(before)
        absorb(session, head, rows, _read_text(previous_note_path(vdir, date_key)))
        change(session)
        refresh_speakers(session)
        text = compose(date_key, head, rows, render(session))
        if _read_text(note) != before:
            continue
        backup = live_backup_path(vdir, date_key)
        if stored is None and before.strip() and not backup.exists():
            atomic_write_text(backup, before)
        if text == before:
            save_session(vdir, date_key, session)
            return session
        if before:
            atomic_write_text(previous_note_path(vdir, date_key), before)
        stage_session(vdir, date_key, session, text)
        atomic_write_text(note, text)
        if _read_text(note) != text:
            raise RuntimeError(f"{note.name} 写入后读回不一致，改写前的全文在 {previous_note_path(vdir, date_key)}")
        settle_session(vdir, date_key, text)
        return session
    raise RuntimeError(f"{note.name} 正在被频繁改动，请稍后再试")


def _peek(vdir: Path, date_key: str, tz_name: str) -> dict[str, Any]:
    """只读地取某天的最新状态：档案 + 笔记上尚未收进档案的改动。"""
    session = load_session(vdir, date_key) or new_session(date_key, tz_name)
    absorb(session, *split_note(_read_text(day_md_path(vdir, date_key))), _read_text(previous_note_path(vdir, date_key)))
    return session


# ---------------------------------------------------------------------------
#  把一批句段放进某一天
# ---------------------------------------------------------------------------
def _match_speakers(
    incoming: dict[str, dict[str, Any]], known: dict[str, dict[str, Any]], taken: set[str]
) -> tuple[dict[str, str], set[str]]:
    """每批录音各自从「说话人 A」编起。声音够像当天已有的某个人，就归到那个人名下；否则换一个当天没用过的字母。
    返回 ({本批 id: 当天 id}, 其中认出是当天已有的人的那些本批 id)。"""
    mapping = {sid: sid for sid in incoming if not sid.startswith("cluster:")}
    pairs = []
    for sid in incoming.keys() - mapping.keys():
        voice = normalize_embedding(decode_vec(incoming[sid].get("centroid")))
        for kid, info in known.items():
            other = normalize_embedding(decode_vec(info.get("centroid")))
            if kid != AMBIENT_ID and voice.size and voice.size == other.size:
                pairs.append((float(voice @ other), sid, kid))
    for cosine, sid, kid in sorted(pairs, reverse=True):
        if cosine >= SAME_PERSON_COSINE and sid not in mapping and kid not in mapping.values():
            mapping[sid] = kid
    recognized = {sid for sid, kid in mapping.items() if kid in known}
    used = taken | set(mapping.values())
    for sid in (s for s in incoming if s not in mapping):
        target, letter = sid, 0
        while target in used:
            target = f"cluster:{index_to_letters(letter)}"
            letter += 1
        mapping[sid] = target
        used.add(target)
    return mapping, recognized


def _place_turns(
    session: dict[str, Any],
    turns: list[dict[str, Any]],
    voices: dict[str, dict[str, Any]],
    embeddings: dict[str, str],
) -> None:
    """把一批句段放进这一天。voices 是这批句段的说话人资料，编号只在这批之内有效。"""
    known = session["speakers"]
    ids = {str(t["id"]) for t in turns}
    recordings = {str(t["file_id"]) for t in turns}
    session["offline_turns"] = [t for t in session["offline_turns"] if t["id"] not in ids]
    taken = {str(t["speaker_id"]) for t in session["offline_turns"]}
    incoming = {sid: voices.get(sid) or {} for sid in dict.fromkeys(str(t["speaker_id"]) for t in turns)}
    mapping, recognized = _match_speakers(incoming, known, taken)

    speakers = dict(known)
    for sid, info in incoming.items():
        target = mapping[sid]
        prev = known[target] if sid in recognized else {}
        label = str(info.get("label") or "")
        if sid.startswith("cluster:"):                  # 临时编号：以当天已有的名字为准，换了字母的随字母改称
            if prev:
                label = str(prev["label"])
            elif target != sid and label.startswith("说话人 "):
                label = f"说话人 {target.removeprefix('cluster:')}"
        clips = list(info.get("clips") or [])
        clips += [c for c in prev.get("clips") or [] if c not in clips and c.get("file_id") not in recordings]
        speakers[target] = {
            "label": label or prev.get("label") or "",
            "hidden": bool(prev.get("hidden", info.get("hidden", False))),
            "clips": clips[:CLIPS_PER_SPEAKER],
            "centroid": info.get("centroid") or prev.get("centroid") or "",
        }
    session["speakers"] = speakers

    # 档案丢失后重新导入同一段录音：笔记里带说话人与秒数的行就是上次写进去的同一句，不重复保留
    fresh = {(str(t["text"]), round(float(t["abs_epoch"]) / 60) + d) for t in turns for d in (-1, 0, 1)}
    session["live_lines"] = [
        x for x in session["live_lines"]
        if not (x["speaker"] and x["has_seconds"] and (x["text"], round(float(x["epoch"]) / 60)) in fresh)
    ]
    session["offline_turns"] += [
        t | {
            "speaker_id": mapping[str(t["speaker_id"])],
            "speaker_label": speakers[mapping[str(t["speaker_id"])]]["label"] or t["speaker_label"],
            "is_self": mapping[str(t["speaker_id"])] == SELF_SPEAKER_ID,
        }
        for t in turns
    ]
    session["turn_embeddings"].update({str(t["id"]): embeddings[t["id"]] for t in turns if t["id"] in embeddings})


def _keep_corrections(session: dict[str, Any], fixed: list[dict[str, Any]]) -> None:
    """重新导入同一段录音时，用户亲手改定的句子以他改的为准。按它在录音里的位置对应：换了模型、切分变了也对得上。"""
    for old in fixed:
        start, end = float(old["rel_start"]), float(old["rel_end"])
        inside = [
            t for t in session["offline_turns"]
            if t["file_id"] == old["file_id"]
            and min(end, t["rel_end"]) - max(start, t["rel_start"]) > 0.5 * (t["rel_end"] - t["rel_start"])
        ]
        if not inside:                                  # 这次没识别出对应的句子，原样留下
            session["offline_turns"].append(dict(old))
            assign_speaker(session, session["offline_turns"][-1], str(old["speaker_label"]))
            continue
        if old.get("text_fixed"):
            inside[0].update(text=old["text"], text_fixed=True, rel_end=max(t["rel_end"] for t in inside))
            covered = {t["id"] for t in inside[1:]}
            session["offline_turns"] = [t for t in session["offline_turns"] if t["id"] not in covered]
            inside = inside[:1]
        if old.get("speaker_fixed"):
            for t in inside:
                assign_speaker(session, t, str(old["speaker_label"]))


def _drop_file(session: dict[str, Any], file_id: str) -> None:
    session["offline_turns"] = [t for t in session["offline_turns"] if t["file_id"] != file_id]
    session["files"].pop(file_id, None)


def _leave_day(vdir: Path, date_key: str, tz_name: str, file_id: str) -> None:
    """文件的句段搬去别的日期后，清掉它在旧日期留下的句段；那天若只剩自动写的标题，连同空笔记一起收走。"""
    session = _rewrite_day(vdir, date_key, tz_name, lambda s: _drop_file(s, file_id))
    note = day_md_path(vdir, date_key)
    if not session["files"] and not session["rendered"] and _read_text(note) == note_title(date_key):
        note.unlink(missing_ok=True)
        session_path(vdir, date_key).unlink(missing_ok=True)


def _clip_paths(session: dict[str, Any] | None) -> set[str]:
    return {str(c["clip_path"]) for info in (session or {}).get("speakers", {}).values() for c in info.get("clips") or []}


def _discard_clips(vdir: Path, clips: set[str]) -> None:
    """删掉 clips 里已没有任何一天引用的试听切片。只动本工具自己的切片目录。"""
    root = meta_dir(vdir) / "clips"
    orphans = {c for c in clips if root in Path(c).parents}
    for path in meta_dir(vdir).glob("????-??-??.session.json") if orphans else ():
        orphans -= _clip_paths(load_session(vdir, path.name[:10]))
    for clip in map(Path, orphans):
        clip.unlink(missing_ok=True)
        with contextlib.suppress(OSError):              # 目录里还有别的切片时删不掉，正合适
            clip.parent.rmdir()


# ---------------------------------------------------------------------------
#  对外操作
# ---------------------------------------------------------------------------
def _live_lines_around(vdir: Path, start_epoch: float, duration_sec: float, tz_name: str) -> list[LiveLine]:
    """文件估算时段前后各两天的实时原话，供锁定录音笔时钟。时钟明显不对(离今天超过 7 天)时，再加上最近 4 天。"""
    tz = ZoneInfo(tz_name)
    first = dt.datetime.fromtimestamp(start_epoch, tz=tz).date()
    last = dt.datetime.fromtimestamp(start_epoch + max(0.0, duration_sec), tz=tz).date()
    days = {first + dt.timedelta(days=d) for d in range(-2, (last - first).days + 3)}
    today = dt.datetime.now(tz).date()
    if abs((today - first).days) > 7:
        days |= {today - dt.timedelta(days=d) for d in range(4)}
    return [
        live_from_dict(x) for day in sorted(days) for x in _peek(vdir, day.isoformat(), tz_name)["live_lines"]
    ]


def commit_batch_to_vault(
    output: PipelineOutput,
    vault_dir: Path | str,
    *,
    tz_name: str = BJ_TZ_NAME,
    use_live_anchor: bool = True,
    file_time_overrides: dict[str, float] | None = None,
) -> dict[str, Any]:
    """离线结果落盘：用实时原话锁定时钟 → 按自然日拆分 → 逐天融合写回。同一文件重复导入时替换它原来的句段。"""
    vdir = Path(vault_dir)
    _require_volume(vdir)
    clips = {c.clip_path for c in output.clips}
    try:
        return _commit(output, vdir, clips, tz_name, use_live_anchor, set(file_time_overrides or ()))
    except BaseException:
        _discard_clips(vdir, clips)
        raise


def _commit(
    output: PipelineOutput, vdir: Path, clips: set[str], tz_name: str, use_live_anchor: bool, timed: set[str]
) -> dict[str, Any]:
    turns_by_file: dict[str, list[OfflineTurn]] = {}
    for t in output.turns:
        turns_by_file.setdefault(t.file_id, []).append(t)

    # 1. 每个文件一份时钟
    calibrations: dict[str, AnchorCalibration] = {}
    files: dict[str, dict[str, Any]] = {}
    for fs in output.files:
        if fs.error:
            continue
        fid, start = fs.file_id, fs.time_resolution.start_epoch
        cal = AnchorCalibration(locked=False, offset_sec=0.0, reason="已跳过实时锚点锁定")
        if use_live_anchor and fid in turns_by_file and not {fid, fs.source_path} & timed:
            around = _live_lines_around(vdir, start, fs.raw_duration_sec, tz_name)
            cal = align_with_live_anchors(turns_by_file[fid], around, start)
        calibrations[fid] = cal
        files[fid] = _file_record(fs, cal)

    def by_day(turns: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        days: dict[str, list[dict[str, Any]]] = {}
        for t in turns:
            at = calibrations[t["file_id"]].map_epoch(files[t["file_id"]]["initial_start_epoch"], float(t["rel_start"]))
            days.setdefault(epoch_to_bj(at, tz_name)[0], []).append(t | {"abs_epoch": at})
        return days

    # 2. 按自然日分开，跨午夜的录音自动落进两天
    turns_by_day = by_day([turn_to_dict(t) for t in output.turns])
    voices = {sid: info | {"centroid": encode_vec(info.get("centroid") or [])} for sid, info in output.clusters.items()}
    embeddings = _longest_samples(output)

    # 3. 先写新的各天，都成功后再清同一文件以前落在别处的句段
    written: dict[str, dict[str, Any]] = {}
    old_clips: set[str] = set()
    with _exclusive(vdir):
        old_days = {fid: days_with_file(vdir, fid) for fid in turns_by_file}
        fixed_by_day = by_day([
            t for fid, days in old_days.items() for dk in days for t in _peek(vdir, dk, tz_name)["offline_turns"]
            if t["file_id"] == fid and (t.get("text_fixed") or t.get("speaker_fixed"))
        ])
        for dk in {*turns_by_day, *(d for days in old_days.values() for d in days)}:
            old_clips |= _clip_paths(load_session(vdir, dk))
        new_days = sorted({*turns_by_day, *fixed_by_day})
        here = {dk: {str(t["file_id"]) for t in turns_by_day.get(dk, []) + fixed_by_day.get(dk, [])} for dk in new_days}
        for dk in new_days:
            def change(session: dict[str, Any], dk: str = dk) -> None:
                session["offline_turns"] = [t for t in session["offline_turns"] if t["file_id"] not in here[dk]]
                _place_turns(session, turns_by_day.get(dk, []), voices, embeddings)
                _keep_corrections(session, fixed_by_day.get(dk, []))
                session["files"].update({fid: files[fid] for fid in here[dk]})

            session = _rewrite_day(vdir, dk, tz_name, change)
            written[dk] = {
                "md_path": str(day_md_path(vdir, dk)),
                "session_path": str(session_path(vdir, dk)),
                "merge_stats": session["merge_stats"],
                "speakers": {
                    sid: {"label": info["label"], "turn_count": info["turn_count"], "clips": len(info["clips"])}
                    for sid, info in session["speakers"].items()
                },
            }
        for fid, days in old_days.items():
            for dk in days:
                if fid not in here.get(dk, ()):
                    _leave_day(vdir, dk, tz_name, fid)
        _discard_clips(vdir, old_clips | clips)

    return {
        "days": written,
        "calibrations": {
            fid: {"locked": c.locked, "offset_sec": c.offset_sec, "inlier_count": c.inlier_count, "reason": c.reason}
            for fid, c in calibrations.items()
        },
    }


def _file_record(fs: FilePipelineSummary, cal: AnchorCalibration) -> dict[str, Any]:
    start = fs.time_resolution.start_epoch
    return {
        "file_id": fs.file_id,
        "source_path": fs.source_path,
        "raw_duration_sec": fs.raw_duration_sec,
        "speech_duration_sec": fs.speech_duration_sec,
        "initial_start_epoch": start,
        "effective_start_epoch": start + cal.offset_sec,
        "time_source": "live_anchor" if cal.locked else fs.time_resolution.source,
        "time_confidence": "high" if cal.locked else fs.time_resolution.confidence,
        "time_warning": "" if cal.locked else fs.time_resolution.warning,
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


def _longest_samples(output: PipelineOutput) -> dict[str, str]:
    """每个文件每个说话人只留最长几句的声纹：越长越准，也免得档案随句数膨胀。"""
    groups: dict[tuple[str, str], list[OfflineTurn]] = {}
    for t in output.turns:
        if output.turn_embeddings.get(t.id):
            groups.setdefault((t.file_id, t.speaker_id), []).append(t)
    return {
        t.id: encode_vec(output.turn_embeddings[t.id])
        for own in groups.values()
        for t in sorted(own, key=lambda t: t.rel_start - t.rel_end)[:SAMPLES_PER_SPEAKER]
    }


def _require_speaker(vdir: Path, date_key: str, speaker_id: str) -> dict[str, Any]:
    session = load_session(vdir, date_key)
    if session is None:
        raise FileNotFoundError(f"没有找到 {date_key} 的离线会话档案：{session_path(vdir, date_key)}")
    session = _peek(vdir, date_key, str(session["tz_name"]))
    refresh_speakers(session)
    if speaker_id not in session["speakers"]:
        raise KeyError(f"{date_key} 的档案里没有说话人 {speaker_id}")
    return session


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
    """给当天某个说话人起名(名下全部句段一起改)，与当天同名的人合并；声纹写入名录，以后自动认得。
    「环境人声」是许多人的混合，只改名，不入名录。"""
    vdir = Path(vault_dir)
    name = SELF_LABEL if mark_as_self else clean_label(new_name)
    if not name:
        raise ValueError("新名称不能为空")
    enroll = voiceprint_db is not None and enroll_to_db and old_speaker_id != AMBIENT_ID

    with _exclusive(vdir):
        session = _require_speaker(vdir, date_key, old_speaker_id)
        own = sorted(
            (t for t in session["offline_turns"] if t["speaker_id"] == old_speaker_id),
            key=lambda t: float(t["rel_start"]) - float(t["rel_end"]),
        )
        samples = [decode_vec(session["turn_embeddings"][t["id"]]) for t in own if t["id"] in session["turn_embeddings"]]
        samples = samples[:10] or [decode_vec(session["speakers"][old_speaker_id]["centroid"])]
        samples = [v for v in samples if v.size]

        if name == SELF_LABEL:
            new_id = SELF_SPEAKER_ID
        elif enroll and voiceprint_db is not None:
            new_id = voiceprint_db.upsert_speaker(name, role="contact")
        else:
            new_id = next(
                (sid for sid, info in session["speakers"].items() if info["label"] == name), f"manual:{name}"
            )

        def change(s: dict[str, Any]) -> None:
            same = [sid for sid, info in s["speakers"].items() if sid in (new_id, old_speaker_id) or info.get("label") == name]
            same.sort(key=lambda sid: sid != new_id)    # 资料以已有的那个人为先
            merged = [s["speakers"].pop(sid) for sid in same]
            for t in s["offline_turns"]:
                if t["speaker_id"] in same:
                    t.update(speaker_id=new_id, speaker_label=name, is_self=new_id == SELF_SPEAKER_ID)
            s["speakers"][new_id] = {
                "label": name,
                "hidden": False,
                "clips": [c for info in merged for c in info.get("clips") or []][:CLIPS_PER_SPEAKER],
                "centroid": next((info["centroid"] for info in merged if info.get("centroid")), ""),
            }

        done = _rewrite_day(vdir, date_key, str(session["tz_name"]), change)
        _discard_clips(vdir, _clip_paths(session) - _clip_paths(done))

    enrolled = 0
    if enroll and voiceprint_db is not None and samples and new_id != old_speaker_id:
        if new_id == SELF_SPEAKER_ID:
            voiceprint_db.upsert_speaker(SELF_LABEL, role="self")
        enrolled = voiceprint_db.add_samples(new_id, samples, model_tag=DEFAULT_MODEL_TAG, source_date=date_key)
    return {
        "date_key": date_key,
        "old_speaker_id": old_speaker_id,
        "new_speaker_id": new_id,
        "new_label": name,
        "enrolled_samples": enrolled,
        "merge_stats": done["merge_stats"],
    }


def hide_speaker_in_session(
    vault_dir: Path | str,
    date_key: str,
    speaker_id: str,
    *,
    hidden: bool = True,
) -> dict[str, Any]:
    """把路人、外放视频的声音从当天笔记里收起或重新显示；句段仍留在档案里。"""
    vdir = Path(vault_dir)
    with _exclusive(vdir):
        tz = str(_require_speaker(vdir, date_key, speaker_id)["tz_name"])
        done = _rewrite_day(vdir, date_key, tz, lambda s: s["speakers"][speaker_id].update(hidden=bool(hidden)))
    return {"date_key": date_key, "speaker_id": speaker_id, "hidden": bool(hidden), "merge_stats": done["merge_stats"]}


def recalibrate_file_time(
    vault_dir: Path | str,
    date_key: str,
    file_id: str,
    new_start_epoch: float,
) -> dict[str, Any]:
    """改正某段录音的开始时刻：它落在各天的全部句段一起平移，跨过午夜的自动换到相应日期。不重新识别。"""
    vdir = Path(vault_dir)
    start = float(new_start_epoch)
    with _exclusive(vdir):
        old_days = days_with_file(vdir, file_id)
        if not old_days:
            raise KeyError(f"{date_key} 的档案里没有录音 {file_id}")
        sources = {dk: _peek(vdir, dk, BJ_TZ_NAME) for dk in old_days}
        tz = str(sources[old_days[0]]["tz_name"])
        record = next(s["files"][file_id] for s in sources.values() if file_id in s["files"]) | {
            "effective_start_epoch": start, "time_source": "manual", "time_confidence": "high", "time_warning": "",
        }
        rate = 1.0 + float((record.get("anchor_calibration") or {}).get("drift_rate") or 0.0)
        moved = {                                       # 句段 → (新时刻, 新日期)
            t["id"]: (at := start + float(t["rel_start"]) * rate, epoch_to_bj(at, tz)[0])
            for s in sources.values() for t in s["offline_turns"] if t["file_id"] == file_id
        }
        if not moved:
            raise KeyError(f"这段录音在笔记里的句子都已删除，没有可校时的内容（{file_id}）")
        new_days = sorted({dk for _, dk in moved.values()})

        for dk in new_days:
            def change(session: dict[str, Any], dk: str = dk) -> None:
                stay = [t for t in session["offline_turns"] if t["file_id"] != file_id or moved.get(t["id"], (0, dk))[1] == dk]
                session["offline_turns"] = [t | {"abs_epoch": moved[t["id"]][0]} if t["id"] in moved else t for t in stay]
                for src, other in sources.items():      # 说话人编号只在各自那天有效，逐天对应过来
                    arriving = [
                        t | {"abs_epoch": moved[t["id"]][0]}
                        for t in other["offline_turns"] if src != dk and t["id"] in moved and moved[t["id"]][1] == dk
                    ]
                    if arriving:
                        _place_turns(session, arriving, other["speakers"], other["turn_embeddings"])
                session["files"][file_id] = record

            _rewrite_day(vdir, dk, tz, change)
        for dk in old_days:
            if dk not in new_days:
                _leave_day(vdir, dk, tz, file_id)
    return {"file_id": file_id, "new_start_epoch": start, "affected_days": sorted({*old_days, *new_days})}


def sentences_on_disk(vault_dir: Path | str, file_id: str) -> int:
    """重新读盘清点：这段录音有多少句真的在笔记里(被收起的说话人只在档案里，也算)。删除原录音之前核对用。"""
    vdir = Path(vault_dir)
    count = 0
    for dk in days_with_file(vdir, file_id):
        session = load_session(vdir, dk) or new_session(dk, BJ_TZ_NAME)
        lines = set(_read_text(day_md_path(vdir, dk)).splitlines())
        shown = {tid for entry in session["rendered"] if entry["line"] in lines for tid in entry["turns"]}
        hidden = {sid for sid, info in session["speakers"].items() if info["hidden"]}
        count += sum(
            t["file_id"] == file_id and (t["id"] in shown or t["speaker_id"] in hidden) for t in session["offline_turns"]
        )
    return count


def mark_source_deleted(vault_dir: Path | str, file_ids: list[str]) -> None:
    """原始录音删除后，在它出现过的每一天的档案里记一笔。"""
    vdir = Path(vault_dir)
    with _exclusive(vdir):
        for fid in file_ids:
            for dk in days_with_file(vdir, fid):
                session = load_session(vdir, dk)
                if session and fid in session["files"]:
                    session["files"][fid]["source_deleted"] = True
                    save_session(vdir, dk, session)
