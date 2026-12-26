#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 argparse/json/os/sys/time/subprocess/contextlib/pathlib、pyyaml；
         依赖 diarize 子包(models/media_time/voiceprint_db/pipeline/writer)；读取 VoiceLog config.yaml
[OUTPUT]: 独立 CLI 与按需批处理子进程入口（run / enroll-self / speakers / rename / hide / recalibrate / ensure-models）；
          原子写 ~/Library/Application Support/VoiceLog/batch_state.json，不干扰实时 state.json
[POS]: 言壤 v2.0 的「进程 B：离线批处理 Worker」。与白天常驻实时引擎 voicelog_menubar.py 物理隔离，
       持有 macOS 防休眠锁，支持 D4 落盘校验后安全即删原音。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_VOICELOG_DIR = str(Path(__file__).resolve().parent)
if _VOICELOG_DIR not in sys.path:
    sys.path.insert(0, _VOICELOG_DIR)

import yaml  # noqa: E402

from diarize.media_time import BJ_TZ_NAME, epoch_to_bj  # noqa: E402
from diarize.models import diarize_models_ready, ensure_diarize_models  # noqa: E402
from diarize.pipeline import (  # noqa: E402
    BatchPipeline,
    PipelineConfig,
    SherpaDiarizer,
    iter_audio_windows,
)
from diarize.voiceprint_db import DEFAULT_MODEL_TAG, VoiceprintDB, default_voiceprint_db_path  # noqa: E402
from diarize.writer import (  # noqa: E402
    commit_batch_to_vault,
    day_md_path,
    hide_speaker_in_session,
    load_session,
    meta_dir,
    recalibrate_file_time,
    rename_speaker_in_session,
    save_session,
    session_path,
)


def default_data_dir() -> Path:
    env = os.environ.get("VOICELOG_DATA_DIR", "").strip()
    return Path(os.path.expanduser(env)) if env else (Path.home() / "Library/Application Support/VoiceLog")


def load_voicelog_config(config_path: Path | None = None) -> dict[str, Any]:
    """读取现行 VoiceLog config.yaml（优先用户数据目录，回退源码目录）。"""
    candidates = [
        config_path,
        default_data_dir() / "config.yaml",
        Path(__file__).resolve().parent / "config.yaml",
    ]
    for p in candidates:
        if p and p.is_file():
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            if isinstance(data, dict):
                return data
    return {}


def build_initial_prompt(cfg: dict[str, Any]) -> str:
    base = str(cfg.get("initial_prompt") or "").strip()
    terms = [str(t).strip() for t in (cfg.get("terms") or []) if str(t).strip()]
    if terms:
        joined = "、".join(terms)
        base = f"{base} 关键词：{joined}".strip()
    return base


def write_batch_state(state_file: Path, payload: dict[str, Any]) -> None:
    """原子更新 batch_state.json，供 SwiftUI 离线工坊实时轮询。"""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(payload)
    payload["heartbeat"] = time.time()
    payload["pid"] = os.getpid()
    fd, tmp = tempfile.mkstemp(prefix=".batch_state.", dir=state_file.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, state_file)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass


@contextlib.contextmanager
def prevent_idle_sleep(enabled: bool = True):
    """夜间通宵批处理防休眠护航：允许熄屏省电，阻止系统进入空闲休眠，退出时必释放。"""
    if not enabled or sys.platform != "darwin":
        yield
        return
    proc = None
    try:
        # caffeinate -i -s -w <pid>：防空闲休眠 + 接电防系统休眠，随当前进程退出自动释放无泄露风险
        proc = subprocess.Popen(
            ["/usr/bin/caffeinate", "-i", "-s", "-w", str(os.getpid())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        proc = None
    try:
        yield
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()


def _verify_durable_commit_and_cleanup(
    source_paths: list[Path],
    commit_result: dict[str, Any],
    vault_dir: Path,
    *,
    delete_source: bool,
) -> list[str]:
    """D4 安全清理门禁：仅当目标日 session.json 与 YYYY-MM-DD.md 均完整落盘非空时，才删除原始大音频。"""
    if not delete_source:
        return []
    days = commit_result.get("days") or {}
    if not days:
        return []
    # 硬校验：所有写入的自然日必须同时具备非空 session.json 和 YYYY-MM-DD.md
    for dk in days:
        sp = session_path(vault_dir, dk)
        mp = day_md_path(vault_dir, dk)
        if not sp.is_file() or sp.stat().st_size < 10:
            raise RuntimeError(f"安全门禁拦截删除：{sp} 未完整落盘")
        if not mp.is_file() or mp.stat().st_size < 10:
            raise RuntimeError(f"安全门禁拦截删除：{mp} 未完整落盘")

    deleted: list[str] = []
    for p in source_paths:
        if p.is_file():
            p.unlink()
            deleted.append(str(p))

    # 回标 session.json 的 source_deleted 状态
    deleted_set = set(deleted)
    for dk in days:
        sess = load_session(vault_dir, dk)
        if not sess:
            continue
        changed = False
        for finfo in (sess.get("files") or {}).values():
            if str(finfo.get("source_path")) in deleted_set:
                finfo["source_deleted"] = True
                changed = True
        if changed:
            save_session(vault_dir, dk, sess)
    return deleted


def cmd_run(args: argparse.Namespace) -> int:
    cfg_raw = load_voicelog_config(Path(args.config) if args.config else None)
    data_dir = default_data_dir()
    state_file = data_dir / "batch_state.json"

    vault_dir = Path(os.path.expanduser(args.vault or cfg_raw.get("vault_path") or "~/voicelog-fallback"))
    whisper_model = str(
        args.whisper_model
        or cfg_raw.get("asr_model")
        or cfg_raw.get("model")
        or (data_dir / "models/sensevoice-small")
    )
    tz_name = str(args.timezone or cfg_raw.get("timezone") or BJ_TZ_NAME)
    db_path = Path(args.db) if args.db else default_voiceprint_db_path()
    models_dir = Path(args.models_dir) if args.models_dir else None

    files = [Path(f).expanduser().resolve() for f in args.files]
    for f in files:
        if not f.is_file():
            print(f"[错误] 文件不存在: {f}", file=sys.stderr)
            return 2

    job_id = dt.datetime.now(ZoneInfo(tz_name)).strftime("%Y%m%d-%H%M%S")
    clips_dir = meta_dir(vault_dir) / "clips" / job_id
    ckpt_db = data_dir / "batch_checkpoint.sqlite"

    def on_progress(evt: dict[str, Any]) -> None:
        write_batch_state(
            state_file,
            {
                "running": True,
                "job_id": job_id,
                "files": [str(f) for f in files],
                "stage": evt.get("stage", ""),
                "pct": evt.get("pct", 0.0),
                "detail": evt.get("detail", ""),
                "err": "",
            },
        )
        if not args.quiet:
            print(f"[{evt.get('stage', ''):10s}] {evt.get('pct', 0.0) * 100:5.1f}%  {evt.get('detail', '')}", flush=True)

    pcfg = PipelineConfig(
        whisper_model=whisper_model,
        models_dir=models_dir,
        checkpoint_db=ckpt_db,
        clips_dir=clips_dir,
        language=str(cfg_raw.get("primary_language") or cfg_raw.get("language") or "zh"),
        initial_prompt=build_initial_prompt(cfg_raw),
        replace_rules=dict(cfg_raw.get("replace") or {}),
        terms=list(cfg_raw.get("terms") or []),
        drop_phrases=list(cfg_raw.get("drop_phrases") or []),
        tz_name=tz_name,
        min_cluster_sec=float(args.min_cluster_sec),
        known_threshold=float(args.known_threshold),
        self_threshold=float(args.self_threshold),
    )

    time_overrides: dict[str, float] = {}
    if args.start_time and len(files) == 1:
        parsed = dt.datetime.strptime(args.start_time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo(tz_name))
        time_overrides[str(files[0])] = parsed.timestamp()

    db = VoiceprintDB(db_path)
    t0 = time.monotonic()

    try:
        with prevent_idle_sleep(enabled=not args.no_sleep_guard):
            on_progress({"stage": "models", "pct": 0.02, "detail": "校验本地声纹与分割模型"})
            ensure_diarize_models(models_dir)
            pipe = BatchPipeline(pcfg, db, progress_cb=on_progress)
            output = pipe.process_files(files, time_overrides=time_overrides or None)
            on_progress({"stage": "merge", "pct": 0.97, "detail": "实时锚点时钟锁定与单文件智能合并"})
            commit_res = commit_batch_to_vault(
                output,
                vault_dir,
                tz_name=tz_name,
                use_live_anchor=not args.no_anchor,
                file_time_overrides=time_overrides or None,
            )
            deleted = _verify_durable_commit_and_cleanup(
                files, commit_res, vault_dir, delete_source=bool(args.delete_source)
            )
    except Exception as e:
        write_batch_state(
            state_file,
            {"running": False, "job_id": job_id, "stage": "error", "pct": 0.0, "detail": "", "err": str(e)},
        )
        raise

    elapsed = round(time.monotonic() - t0, 1)
    summary = {
        "running": False,
        "job_id": job_id,
        "stage": "done",
        "pct": 1.0,
        "elapsed_sec": elapsed,
        "files_processed": [
            {
                "file_id": fs.file_id,
                "source": fs.source_path,
                "raw_sec": fs.raw_duration_sec,
                "speech_sec": fs.speech_duration_sec,
                "turns": fs.turn_count,
            }
            for fs in output.files
        ],
        "calibrations": commit_res["calibrations"],
        "days": commit_res["days"],
        "clips_count": len(output.clips),
        "deleted_sources": deleted,
        "err": "",
    }
    write_batch_state(state_file, summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _extract_campp_windows(wav: Any, diarizer: SherpaDiarizer, win_sec: float = 4.0) -> list[Any]:
    import numpy as np

    sr = 16000
    arr = np.asarray(wav, dtype=np.float32).reshape(-1)
    if arr.size < sr * 2:
        return []
    win = int(win_sec * sr)
    step = max(sr * 2, win // 2)
    embs = []
    if arr.size <= win:
        vec = diarizer.extract_embedding(arr)
        if vec.size > 0:
            embs.append(vec)
        return embs
    for off in range(0, arr.size - sr * 2 + 1, step):
        chunk = arr[off: off + win]
        if chunk.size >= sr * 2:
            vec = diarizer.extract_embedding(chunk)
            if vec.size > 0:
                embs.append(vec)
    return embs


def cmd_enroll_self(args: argparse.Namespace) -> int:
    """用一段 15-30s 清晰语音注册 CAM++ 声纹到 voiceprints.sqlite（支持 --name 与 --sync-ecapa）。"""
    import numpy as np

    audio_path = Path(args.audio).expanduser().resolve()
    if not audio_path.is_file():
        print(f"[错误] 音频文件不存在: {audio_path}", file=sys.stderr)
        return 2
    target_name = str(getattr(args, "name", "我") or "我").strip() or "我"
    is_self = (target_name == "我")
    diarizer = SherpaDiarizer(Path(args.models_dir) if args.models_dir else None)
    embs = []
    all_wavs = []
    for _, _, wav in iter_audio_windows(audio_path, window_sec=30.0, overlap_sec=0.0):
        all_wavs.append(wav)
        embs.extend(_extract_campp_windows(wav, diarizer))
    if not embs:
        print("[错误] 音频过短或无有效人声，无法提取声纹", file=sys.stderr)
        return 1
    db = VoiceprintDB(Path(args.db) if args.db else default_voiceprint_db_path())
    today_str = dt.date.today().isoformat()
    if is_self:
        sid = db.enroll_self(embs, model_tag=DEFAULT_MODEL_TAG, source_date=today_str)
    else:
        sid = db.upsert_speaker(target_name, role="contact")
        db.add_samples(sid, embs, model_tag=DEFAULT_MODEL_TAG, source_date=today_str)

    ecapa_synced = False
    if is_self and getattr(args, "sync_ecapa", False) and all_wavs:
        try:
            import speaker as live_speaker

            cfg_raw = load_voicelog_config(Path(args.config) if args.config else None)
            prof_path = str(cfg_raw.get("speaker_profile") or "~/voicelog-models/speaker_profile.npy")
            gate = live_speaker.SpeakerGate(prof_path)
            if gate.available():
                ecapa_synced = bool(gate.enroll(np.concatenate(all_wavs)))
        except Exception:
            ecapa_synced = False

    print(
        json.dumps(
            {
                "ok": True,
                "speaker_id": sid,
                "name": target_name,
                "samples_added": len(embs),
                "ecapa_synced": ecapa_synced,
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_enroll_mic(args: argparse.Namespace) -> int:
    """直接通过本机麦克风朗读录制注册声纹（使用 callback 模式避开 CoreAudio 阻塞 read 死锁）：
    注册「我」时同步写入离线 CAM++ voiceprints.sqlite 与实时 ECAPA speaker_profile.npy，一录双通。"""
    import queue as _queue
    import numpy as np
    import sounddevice as sd

    sr = 16000
    target_sec = max(6.0, float(args.seconds))
    max_sec = max(target_sec * 3.0, 90.0)
    floor_dbfs = float(args.floor_dbfs)
    target_name = str(args.name or "我").strip() or "我"
    is_self = (target_name == "我")

    cfg_raw = load_voicelog_config(Path(args.config) if args.config else None)
    voiced_chunks: list[np.ndarray] = []
    voiced_sec = 0.0
    elapsed = 0.0
    q: _queue.Queue[np.ndarray] = _queue.Queue()

    def emit_progress(phase: str, extra: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {
            "phase": phase,
            "voiced_sec": round(voiced_sec, 1),
            "target_sec": target_sec,
            "progress": round(min(1.0, voiced_sec / target_sec), 3),
        }
        if extra:
            payload.update(extra)
        print(json.dumps(payload, ensure_ascii=False), flush=True)

    dev = cfg_raw.get("input_device")
    if isinstance(dev, str) and dev.strip():
        matched = None
        for idx, d in enumerate(sd.query_devices()):
            if d.get("max_input_channels", 0) > 0 and dev.lower() in str(d.get("name", "")).lower():
                matched = idx
                break
        dev = matched

    def _cb(indata, frames, time_info, status):
        q.put(indata[:, 0].astype(np.float32, copy=True))

    emit_progress("listening")
    last_emit = 0.0
    with sd.InputStream(samplerate=sr, channels=1, dtype="float32", blocksize=512, device=dev, callback=_cb):
        while voiced_sec < target_sec and elapsed < max_sec:
            try:
                arr = q.get(timeout=0.5)
            except _queue.Empty:
                elapsed += 0.5
                continue
            elapsed += arr.size / sr
            rms = float(np.sqrt(np.mean(np.square(arr, dtype=np.float64))))
            dbfs = float(20.0 * np.log10(max(rms, 1e-6)))
            if dbfs > floor_dbfs:
                voiced_chunks.append(arr)
                voiced_sec += arr.size / sr
            now_m = time.monotonic()
            if now_m - last_emit >= 0.2:
                last_emit = now_m
                emit_progress("recording", {"dbfs": round(dbfs, 1)})

    if voiced_sec < 4.0 or not voiced_chunks:
        emit_progress("error", {"err": "未采集到足够清晰人声，请靠近麦克风自然朗读后再试"})
        return 1

    emit_progress("extracting")
    wav = np.concatenate(voiced_chunks)
    diarizer = SherpaDiarizer(Path(args.models_dir) if args.models_dir else None)
    embs = _extract_campp_windows(wav, diarizer)
    if not embs:
        emit_progress("error", {"err": "声纹特征提取失败，请重录"})
        return 1

    db = VoiceprintDB(Path(args.db) if args.db else default_voiceprint_db_path())
    today_str = dt.date.today().isoformat()
    if is_self:
        sid = db.enroll_self(embs, model_tag=DEFAULT_MODEL_TAG, source_date=today_str)
    else:
        sid = db.upsert_speaker(target_name, role="contact")
        db.add_samples(sid, embs, model_tag=DEFAULT_MODEL_TAG, source_date=today_str)

    # 注册「我」时顺手同步更新实时引擎的 ECAPA speaker_profile.npy，真正做到全 App 只录一次
    ecapa_synced = False
    if is_self and not args.skip_ecapa:
        try:
            import speaker as live_speaker

            prof_path = str(cfg_raw.get("speaker_profile") or "~/voicelog-models/speaker_profile.npy")
            gate = live_speaker.SpeakerGate(prof_path)
            if gate.available():
                ecapa_synced = bool(gate.enroll(wav))
        except Exception:
            ecapa_synced = False

    emit_progress(
        "done",
        {
            "ok": True,
            "speaker_id": sid,
            "name": target_name,
            "samples_added": len(embs),
            "ecapa_synced": ecapa_synced,
        },
    )
    return 0


def cmd_speakers(args: argparse.Namespace) -> int:
    db = VoiceprintDB(Path(args.db) if args.db else default_voiceprint_db_path())
    print(json.dumps(db.list_speakers(), ensure_ascii=False, indent=2))
    return 0


def cmd_rename_contact(args: argparse.Namespace) -> int:
    db = VoiceprintDB(Path(args.db) if args.db else default_voiceprint_db_path())
    db.rename_speaker(args.speaker_id, args.to_name)
    print(json.dumps({"ok": True, "speaker_id": args.speaker_id, "name": args.to_name}, ensure_ascii=False))
    return 0


def cmd_delete_speaker(args: argparse.Namespace) -> int:
    db = VoiceprintDB(Path(args.db) if args.db else default_voiceprint_db_path())
    db.delete_speaker(args.speaker_id)
    print(json.dumps({"ok": True, "deleted": args.speaker_id}, ensure_ascii=False))
    return 0


def cmd_rename(args: argparse.Namespace) -> int:
    cfg_raw = load_voicelog_config(Path(args.config) if args.config else None)
    vault_dir = Path(os.path.expanduser(args.vault or cfg_raw.get("vault_path") or "~/voicelog-fallback"))
    db = VoiceprintDB(Path(args.db) if args.db else default_voiceprint_db_path())
    res = rename_speaker_in_session(
        vault_dir,
        args.date,
        args.from_id,
        args.to_name,
        voiceprint_db=db,
        enroll_to_db=not args.no_enroll,
        mark_as_self=bool(args.as_self),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_hide(args: argparse.Namespace) -> int:
    cfg_raw = load_voicelog_config(Path(args.config) if args.config else None)
    vault_dir = Path(os.path.expanduser(args.vault or cfg_raw.get("vault_path") or "~/voicelog-fallback"))
    res = hide_speaker_in_session(vault_dir, args.date, args.speaker, hidden=not args.unhide)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_recalibrate(args: argparse.Namespace) -> int:
    cfg_raw = load_voicelog_config(Path(args.config) if args.config else None)
    vault_dir = Path(os.path.expanduser(args.vault or cfg_raw.get("vault_path") or "~/voicelog-fallback"))
    tz_name = str(args.timezone or cfg_raw.get("timezone") or BJ_TZ_NAME)
    parsed = dt.datetime.strptime(args.start, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo(tz_name))
    res = recalibrate_file_time(vault_dir, args.date, args.file_id, parsed.timestamp())
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_ensure_models(args: argparse.Namespace) -> int:
    mdir = Path(args.models_dir) if args.models_dir else None
    ready_before = diarize_models_ready(mdir)
    paths = ensure_diarize_models(
        mdir,
        progress_cb=lambda name, p: print(f"[download] {name}: {p * 100:.1f}%", flush=True),
    )
    print(
        json.dumps(
            {
                "already_ready": ready_before,
                "segmentation": str(paths["segmentation"]),
                "embedding": str(paths["embedding"]),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_ensure_sensevoice(args: argparse.Namespace) -> int:
    import transcribe_sensevoice

    dest = Path(args.dest) if args.dest else transcribe_sensevoice.default_sensevoice_dir()
    ready_before = transcribe_sensevoice.sensevoice_ready(dest)
    out = transcribe_sensevoice.ensure_sensevoice_model(
        dest,
        progress_cb=lambda p: print(json.dumps({"model": "sensevoice", "pct": round(p * 100, 1)}, ensure_ascii=False), flush=True),
    )
    print(json.dumps({"ok": True, "already_ready": ready_before, "path": str(out)}, ensure_ascii=False))
    return 0


def _write_config_str(config_path: Path, key: str, value: str) -> None:
    import re as _re

    text = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    line = f'{key}: "{value}"'
    if _re.search(rf"(?m)^{_re.escape(key)}:.*$", text):
        text = _re.sub(rf"(?m)^{_re.escape(key)}:.*$", line, text)
    else:
        text = text.rstrip("\n") + "\n" + line + "\n"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(text, encoding="utf-8")


def cmd_set_model(args: argparse.Namespace) -> int:
    """将当前识别模型切换为 sensevoice / turbo / small / base / tiny，安全写入 config.yaml 的 asr_model。"""
    import model_fetch

    model_id = str(args.model_id).strip().lower()
    data_dir = default_data_dir()
    dest = (data_dir / "models" / "sensevoice-small") if model_id == "sensevoice" else (data_dir / "models" / f"whisper-mlx-{model_id}")
    if not model_fetch.model_ready(dest):
        print(f"[错误] 模型尚未下载就绪: {dest}", file=sys.stderr)
        return 1
    cfg_path = Path(args.config) if args.config else (data_dir / "config.yaml")
    _write_config_str(cfg_path, "asr_model", str(dest))
    if model_id != "sensevoice":
        _write_config_str(cfg_path, "model", str(dest))
    print(json.dumps({"ok": True, "model_id": model_id, "path": str(dest), "config": str(cfg_path)}, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="batch_worker", description="言壤 v2.0 离线长音频声纹分离与单文件融合 Worker")
    p.add_argument("--config", default="", help="VoiceLog config.yaml 路径")
    p.add_argument("--vault", default="", help="工作日志目录(覆盖 config.yaml)")
    p.add_argument("--db", default="", help="声纹名录 SQLite 路径")
    p.add_argument("--models-dir", default="", help="Pyannote + CAM++ 模型目录")
    p.add_argument("--timezone", default="", help="时区(默认 Asia/Shanghai)")

    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="执行离线多说话人转写、实时锚点校准与单文件融合")
    r.add_argument("files", nargs="+", help="MP4/MP3/M4A/WAV 音频文件路径")
    r.add_argument("--whisper-model", default="", help="MLX Whisper 模型路径")
    r.add_argument("--delete-source", action="store_true", help="D4 策略：校验落盘与切片完整后立即删除原始大音频")
    r.add_argument("--no-anchor", action="store_true", help="关闭白天实时日志锚点时钟锁定")
    r.add_argument("--no-sleep-guard", action="store_true", help="关闭 macOS 防休眠锁")
    r.add_argument("--start-time", default="", help="手动指定单文件北京起始时刻 'YYYY-MM-DD HH:MM:SS'")
    r.add_argument("--min-cluster-sec", type=float, default=15.0, help="未知人最小成簇秒数(低于归环境人声)")
    r.add_argument("--known-threshold", type=float, default=0.54, help="熟人单句匹配余弦阈值(CAM++ 跨麦校准)")
    r.add_argument("--self-threshold", type=float, default=0.52, help="机主单句匹配余弦阈值(CAM++ 跨麦校准)")
    r.add_argument("--quiet", action="store_true", help="仅输出最终 JSON 摘要")
    r.set_defaults(func=cmd_run)

    es = sub.add_parser("enroll-self", help="从本地录音注册本人或熟人的 CAM++ 声纹")
    es.add_argument("audio", help="15-30 秒清晰语音文件")
    es.add_argument("--name", default="我", help="姓名，默认「我」")
    es.add_argument("--sync-ecapa", action="store_true", help="注册本人时同步写入实时 ECAPA 声纹档")
    es.set_defaults(func=cmd_enroll_self)

    em_mic = sub.add_parser("enroll-mic", help="直接通过麦克风朗读录制注册本人或熟人声纹(同步 CAM++ 与实时 ECAPA)")
    em_mic.add_argument("--name", default="我", help="姓名，默认「我」(机主)；填熟人名则建联系人档案")
    em_mic.add_argument("--seconds", type=float, default=20.0, help="目标有效语音秒数(默认 20s)")
    em_mic.add_argument("--floor-dbfs", type=float, default=-42.0, help="判定有效人声的响度门槛(dBFS)")
    em_mic.add_argument("--skip-ecapa", action="store_true", help="不同步实时 ECAPA 档案")
    em_mic.set_defaults(func=cmd_enroll_mic)

    sp = sub.add_parser("speakers", help="列出本地声纹名录")
    sp.set_defaults(func=cmd_speakers)

    rc_sp = sub.add_parser("rename-contact", help="重命名声纹名录中的联系人")
    rc_sp.add_argument("--id", dest="speaker_id", required=True, help="speaker_id")
    rc_sp.add_argument("--to", dest="to_name", required=True, help="新名称")
    rc_sp.set_defaults(func=cmd_rename_contact)

    dl_sp = sub.add_parser("delete-speaker", help="从本地声纹名录删除指定说话人")
    dl_sp.add_argument("--id", dest="speaker_id", required=True, help="speaker_id")
    dl_sp.set_defaults(func=cmd_delete_speaker)

    rn = sub.add_parser("rename", help="将未知说话人备注为真实姓名并写入声纹库 + 原子改写工作日志")
    rn.add_argument("--date", required=True, help="北京日期 YYYY-MM-DD")
    rn.add_argument("--from", dest="from_id", required=True, help="原 speaker_id，如 cluster:A")
    rn.add_argument("--to", dest="to_name", required=True, help="目标姓名，如 老王 或 我")
    rn.add_argument("--no-enroll", action="store_true", help="只改当前文档，不入声纹库")
    rn.add_argument("--as-self", action="store_true", help="将其归为机主「我」并重新与实时日志去重合并")
    rn.set_defaults(func=cmd_rename)

    hd = sub.add_parser("hide", help="将偶发路人/环境人声从当日文档隐藏或恢复")
    hd.add_argument("--date", required=True, help="北京日期 YYYY-MM-DD")
    hd.add_argument("--speaker", required=True, help="speaker_id，如 cluster:B 或 ambient")
    hd.add_argument("--unhide", action="store_true", help="恢复显示")
    hd.set_defaults(func=cmd_hide)

    rc = sub.add_parser("recalibrate", help="0 秒无重算校准某文件真实北京起始时刻")
    rc.add_argument("--date", required=True, help="当前所在自然日 YYYY-MM-DD")
    rc.add_argument("--file-id", required=True, help="文件指纹 file_id")
    rc.add_argument("--start", required=True, help="真实北京开始时刻 'YYYY-MM-DD HH:MM:SS'")
    rc.set_defaults(func=cmd_recalibrate)

    em = sub.add_parser("ensure-models", help="预下载并校验 Pyannote 3.0 与 CAM++ ONNX 模型")
    em.set_defaults(func=cmd_ensure_models)

    sv = sub.add_parser("ensure-sensevoice", help="下载并校验达摩院 SenseVoice-Small int8 ONNX 模型")
    sv.add_argument("--dest", default="", help="目标目录(默认 VoiceLog/models/sensevoice-small)")
    sv.set_defaults(func=cmd_ensure_sensevoice)

    sm = sub.add_parser("set-model", help="切换当前语音识别模型(sensevoice/turbo/small/base/tiny)")
    sm.add_argument("model_id", choices=["sensevoice", "turbo", "small", "base", "tiny"])
    sm.set_defaults(func=cmd_set_model)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
