#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 argparse/json/subprocess/threading 等、numpy；依赖 diarize 子包(管线、写回、声纹名录、模型)、
         asr(识别模型与提示词)、config_store(配置)、day_note(默认笔记目录)、storage(数据目录、锁、原子写)、i18n(识别语言)
[OUTPUT]: 命令行入口 main：run / enroll-self / speakers / rename / rename-contact / delete-speaker / hide / recalibrate /
          ensure-models / ensure-sensevoice；运行进度写入数据目录的 batch_state.json
[POS]: 言壤的离线进程，与实时引擎各跑各的，只共用数据目录与笔记锁。结果以 JSON 写到标准输出；
       失败时退出码非 0，标准错误最后一行是「[错误] 」开头、可以直接给用户看的原因。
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
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_VOICELOG_DIR = str(Path(__file__).resolve().parent)
if _VOICELOG_DIR not in sys.path:
    sys.path.insert(0, _VOICELOG_DIR)

import asr  # noqa: E402
import config_store  # noqa: E402
import i18n  # noqa: E402
from day_note import DEFAULT_VAULT  # noqa: E402
from diarize.audio_io import SR, fast_file_fingerprint, iter_audio_windows  # noqa: E402
from diarize.checkpoint import CheckpointStore  # noqa: E402
from diarize.media_time import local_zone_name  # noqa: E402
from diarize.models import diarize_models_ready, ensure_diarize_models  # noqa: E402
from diarize.pipeline import BatchPipeline, FilePipelineSummary, PipelineConfig  # noqa: E402
from diarize.speaker_model import SherpaDiarizer, speech_regions, voice_windows  # noqa: E402
from diarize.voiceprint_db import DEFAULT_MODEL_TAG, SELF_SPEAKER_NAME, VoiceprintDB  # noqa: E402
from diarize.writer import (  # noqa: E402
    commit_batch_to_vault,
    hide_speaker_in_session,
    mark_source_deleted,
    meta_dir,
    recalibrate_file_time,
    rename_speaker_in_session,
    sentences_on_disk,
)
from storage import atomic_write_text, data_dir, file_lock, volume_ready  # noqa: E402
from text_polish import clean_rules, clean_terms  # noqa: E402

ERROR_MARK = "[错误] "
HEARTBEAT_SEC = 5.0
ENROLL_MIN_SEC = 4.0
ENROLL_MAX_SEC = 90.0


class WorkerError(Exception):
    """可以直接给用户看的失败原因。"""


# ---------------------------------------------------------------------------
#  公共部分
# ---------------------------------------------------------------------------
@dataclass
class _Settings:
    cfg: dict[str, Any]
    vault: Path
    tz_name: str

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.tz_name)


def _settings(args: argparse.Namespace) -> _Settings:
    """读配置并套用命令行参数。识别语言、时区与实时引擎用同一套规则，两边写出来的笔记才对得上。"""
    path = Path(args.config).expanduser() if args.config else data_dir() / "config.yaml"
    if not args.config and not path.is_file():
        path = Path(_VOICELOG_DIR) / "config.yaml"      # 源码运行时配置放在代码旁边
    cfg, problem = config_store.load(path)
    if problem:
        print(f"[提醒] {problem}", file=sys.stderr)
    i18n.set_language(str(cfg.get("ui_language") or ""))
    i18n.set_primary(str(cfg.get("primary_language") or ""))
    i18n.set_secondary(str(cfg.get("secondary_language") or ""))
    tz_name = str(args.timezone or cfg.get("timezone") or local_zone_name())
    try:
        ZoneInfo(tz_name)
    except (KeyError, ValueError, OSError):
        print(f"[提醒] 无法识别时区 {tz_name}，改用系统时区", file=sys.stderr)
        tz_name = local_zone_name()
    vault = Path(args.vault or cfg.get("vault_path") or DEFAULT_VAULT).expanduser()
    return _Settings(cfg, vault, tz_name)


def _database(args: argparse.Namespace) -> VoiceprintDB:
    return VoiceprintDB(Path(args.db) if args.db else None)


def _models_dir(args: argparse.Namespace) -> Path | None:
    return Path(args.models_dir) if args.models_dir else None


def _moment(text: str, zone: ZoneInfo) -> float:
    try:
        return dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=zone).timestamp()
    except ValueError:
        raise WorkerError("时刻的写法应为 2026-12-25 14:30:00") from None


def _print(payload: Any) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


class _Status:
    """batch_state.json，界面每秒读一次。模型一算就是几分钟，由后台线程续写心跳，界面才分得清「在忙」和「死了」。"""

    def __init__(self, path: Path, **fields: Any):
        self._path = path
        self._fields = fields
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def write(self, **fields: Any) -> None:
        with self._lock:
            self._fields.update(fields)
            payload = {**self._fields, "heartbeat": time.time(), "pid": os.getpid()}
            with contextlib.suppress(OSError):          # 进度写不进去，不该连累转写
                atomic_write_text(self._path, json.dumps(payload, ensure_ascii=False))

    def _beat(self) -> None:
        while not self._stop.wait(HEARTBEAT_SEC):
            self.write()

    def __enter__(self) -> "_Status":
        self._thread = threading.Thread(target=self._beat, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self._stop.set()
        self._thread.join()


@contextlib.contextmanager
def prevent_idle_sleep(enabled: bool = True):
    """处理期间允许熄屏、阻止系统休眠。caffeinate 盯着本进程，进程无论怎样结束它都会退出。"""
    proc = None
    if enabled and sys.platform == "darwin":
        with contextlib.suppress(OSError):
            proc = subprocess.Popen(
                ["/usr/bin/caffeinate", "-i", "-s", "-w", str(os.getpid())],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
    try:
        yield
    finally:
        if proc is not None:
            proc.terminate()
            proc.wait()


# ---------------------------------------------------------------------------
#  run：离线转写
# ---------------------------------------------------------------------------
def clean_sources(files: list[FilePipelineSummary], vault: Path) -> tuple[list[str], list[dict[str, str]]]:
    """「处理完删除原录音」：逐个文件把关，内容完整地变成了文字、且能从笔记里读回来的才删。
    返回 (删掉的路径, 留下的 [{source, reason}])。"""
    gone: list[FilePipelineSummary] = []
    kept: list[dict[str, str]] = []
    for fs in files:
        source = Path(fs.source_path)
        reason = fs.error or fs.problem or ("" if fs.turn_count else "没有识别出文字")
        if not reason and sentences_on_disk(vault, fs.file_id) < fs.turn_count:
            reason = "从笔记里读回来的句数不够"
        if not reason:
            try:
                if fast_file_fingerprint(source) == fs.file_id:
                    source.unlink()
                else:
                    reason = "处理期间文件有变动"
            except OSError as e:
                reason = f"无法删除：{e.strerror or type(e).__name__}"
        if reason:
            kept.append({"source": fs.source_path, "reason": reason})
        else:
            gone.append(fs)
    if gone:
        mark_source_deleted(vault, [fs.file_id for fs in gone])
    return [fs.source_path for fs in gone], kept


def cmd_run(args: argparse.Namespace) -> int:
    s = _settings(args)
    data = data_dir()
    files = [Path(f).expanduser().resolve() for f in args.files]
    job_id = dt.datetime.now(s.zone).strftime("%Y%m%d-%H%M%S")
    checkpoint = data / "batch_checkpoint.sqlite"
    status = _Status(
        data / "batch_state.json",
        running=True, job_id=job_id, files=[str(f) for f in files], stage="models", pct=0.01, detail="正在准备", err="",
    )

    def progress(event: dict[str, Any]) -> None:
        status.write(**event)
        if not args.quiet:
            print(f"[{event['stage']:10s}] {event['pct'] * 100:5.1f}%  {event['detail']}", flush=True)

    with file_lock(data / "batch.lock", timeout=0) as alone:
        if not alone:
            raise WorkerError("另一个离线任务正在进行，请等它完成")
        started = time.monotonic()
        with status, prevent_idle_sleep(not args.no_sleep_guard):
            status.write()
            try:
                summary = _run(args, s, files, job_id, checkpoint, progress)
            except Exception as e:
                status.write(running=False, stage="error", detail="", err=_reason(e))
                raise
            status.write(
                running=False, stage="done", pct=1.0, elapsed_sec=round(time.monotonic() - started, 1), **summary
            )
    return _print({"job_id": job_id, **summary})


def _run(
    args: argparse.Namespace, s: _Settings, files: list[Path], job_id: str, checkpoint: Path, progress: Any
) -> dict[str, Any]:
    if not volume_ready(s.vault):
        raise WorkerError(f"日志所在的磁盘没有连接：{s.vault}")
    model = args.whisper_model or asr.resolve_model(s.cfg, data_dir() / "models", asr.bundled_models())
    if asr.model_missing(model):
        raise WorkerError("语音识别模型还没有下载，请先在设置里下载")
    progress({"stage": "models", "pct": 0.02, "detail": "检查分声组件"})
    ensure_diarize_models(_models_dir(args))

    overrides = {}
    if args.start_time:
        if len(files) != 1:
            raise WorkerError("一次只能给一个文件指定开始时刻")
        overrides[str(files[0])] = _moment(args.start_time, s.zone)
    terms = clean_terms(s.cfg.get("terms"))
    pipeline = BatchPipeline(
        PipelineConfig(
            whisper_model=model,
            models_dir=_models_dir(args),
            checkpoint_db=checkpoint,
            clips_dir=meta_dir(s.vault) / "clips" / job_id,
            language=i18n.whisper_lang(),
            initial_prompt=asr.build_prompt(s.cfg.get("initial_prompt"), terms),
            replace_rules=clean_rules(s.cfg.get("replace")),
            terms=terms,
            drop_phrases=clean_terms(s.cfg.get("drop_phrases")),
            tz_name=s.tz_name,
            min_cluster_sec=args.min_cluster_sec,
            known_threshold=args.known_threshold,
            self_threshold=args.self_threshold,
        ),
        _database(args),
        progress_cb=progress,
    )
    output = pipeline.process_files(list(files), time_overrides=overrides)
    progress({"stage": "merge", "pct": 0.97, "detail": "与实时记录对时、合并进当天笔记"})
    committed = commit_batch_to_vault(
        output, s.vault, tz_name=s.tz_name, use_live_anchor=not args.no_anchor, file_time_overrides=overrides
    )
    deleted: list[str] = []
    kept: list[dict[str, str]] = []
    if args.delete_source:
        deleted, kept = clean_sources(output.files, s.vault)
        CheckpointStore(checkpoint).forget([f.file_id for f in output.files if f.source_path in deleted])

    days = committed["days"]
    detail = f"写入 {len(days)} 天的笔记，共 {len(output.turns)} 句" if days else "没有听到人声，笔记没有变化"
    return {
        "detail": detail,
        "warnings": [f"{Path(f.source_path).name}：{f.error or f.problem}" for f in output.files if f.error or f.problem],
        "files_processed": [
            {
                "file_id": f.file_id, "source": f.source_path, "raw_sec": f.raw_duration_sec,
                "speech_sec": f.speech_duration_sec, "turns": f.turn_count, "problem": f.problem, "error": f.error,
            }
            for f in output.files
        ],
        "calibrations": committed["calibrations"],
        "days": days,
        "clips_count": len(output.clips),
        "deleted_sources": deleted,
        "kept_sources": kept,
    }


# ---------------------------------------------------------------------------
#  声纹名录
# ---------------------------------------------------------------------------
def cmd_enroll_self(args: argparse.Namespace) -> int:
    """从一段录音里取有人声的部分，登记为某个人的声纹。"""
    import numpy as np

    source = Path(args.audio).expanduser().resolve()
    name = args.name.strip() or SELF_SPEAKER_NAME
    voiced: list[Any] = []
    for _, _, wav in iter_audio_windows(source, window_sec=60.0):
        voiced += [wav[a:b] for a, b in speech_regions(wav, 0.5, 250, 300)]
        if sum(v.size for v in voiced) >= ENROLL_MAX_SEC * SR:
            break
    speech = np.concatenate(voiced) if voiced else np.zeros(0, dtype=np.float32)
    if speech.size < ENROLL_MIN_SEC * SR:
        raise WorkerError(f"有效人声不足 {ENROLL_MIN_SEC:.0f} 秒，请换一段更长、更清晰的录音")
    voices = voice_windows(speech[:int(ENROLL_MAX_SEC * SR)], SherpaDiarizer(_models_dir(args)))
    if not voices:
        raise WorkerError("没能提取出声纹，请换一段更清晰的录音")

    db, today = _database(args), dt.date.today().isoformat()
    if name == SELF_SPEAKER_NAME:
        speaker_id = db.enroll_self(voices, model_tag=DEFAULT_MODEL_TAG, source_date=today)
    else:
        speaker_id = db.upsert_speaker(name, role="contact")
        db.add_samples(speaker_id, voices, model_tag=DEFAULT_MODEL_TAG, source_date=today)

    live_synced = False
    if name == SELF_SPEAKER_NAME and args.sync_ecapa:   # 同一段朗读顺带登记到实时声纹门，用户只需录一次
        from speaker import DEFAULT_PROFILE, SpeakerGate

        gate = SpeakerGate(str(_settings(args).cfg.get("speaker_profile") or DEFAULT_PROFILE))
        live_synced = gate.available() and gate.enroll(speech)
        if not live_synced:
            print(f"[提醒] 实时声纹没有更新：{gate.last_err or '缺少声纹组件'}", file=sys.stderr)
    return _print({
        "ok": True, "speaker_id": speaker_id, "name": name, "samples_added": len(voices), "ecapa_synced": live_synced,
    })


def cmd_speakers(args: argparse.Namespace) -> int:
    return _print(_database(args).list_speakers())


def cmd_rename_contact(args: argparse.Namespace) -> int:
    kept_id = _database(args).rename_speaker(args.speaker_id, args.to_name)
    return _print({"ok": True, "speaker_id": kept_id, "name": args.to_name})


def cmd_delete_speaker(args: argparse.Namespace) -> int:
    _database(args).delete_speaker(args.speaker_id)
    return _print({"ok": True, "deleted": args.speaker_id})


# ---------------------------------------------------------------------------
#  改写某一天的笔记
# ---------------------------------------------------------------------------
def cmd_rename(args: argparse.Namespace) -> int:
    return _print(rename_speaker_in_session(
        _settings(args).vault, args.date, args.from_id, args.to_name,
        voiceprint_db=_database(args), enroll_to_db=not args.no_enroll, mark_as_self=args.as_self,
    ))


def cmd_hide(args: argparse.Namespace) -> int:
    return _print(hide_speaker_in_session(_settings(args).vault, args.date, args.speaker, hidden=not args.unhide))


def cmd_recalibrate(args: argparse.Namespace) -> int:
    s = _settings(args)
    return _print(recalibrate_file_time(s.vault, args.date, args.file_id, _moment(args.start, s.zone)))


# ---------------------------------------------------------------------------
#  模型
# ---------------------------------------------------------------------------
def cmd_ensure_models(args: argparse.Namespace) -> int:
    ready_before = diarize_models_ready(_models_dir(args))
    paths = ensure_diarize_models(
        _models_dir(args),
        progress_cb=lambda name, p: print(json.dumps({"model": name, "pct": round(p * 100, 1)}), flush=True),
    )
    return _print({"ok": True, "already_ready": ready_before, **{k: str(v) for k, v in paths.items()}})


def cmd_ensure_sensevoice(args: argparse.Namespace) -> int:
    import transcribe_sensevoice

    dest = transcribe_sensevoice.ensure_sensevoice_model(
        Path(args.dest) if args.dest else None,
        progress_cb=lambda p: print(json.dumps({"model": "sensevoice", "pct": round(p * 100, 1)}), flush=True),
    )
    return _print({"ok": True, "path": str(dest)})


# ---------------------------------------------------------------------------
#  命令行
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="batch_worker", description="言壤离线进程：长录音转写、区分说话人、合并进当天笔记")
    p.add_argument("--config", default="", help="config.yaml 路径")
    p.add_argument("--vault", default="", help="笔记目录(优先于配置)")
    p.add_argument("--db", default="", help="声纹名录 SQLite 路径")
    p.add_argument("--models-dir", default="", help="分声模型目录")
    p.add_argument("--timezone", default="", help="时区(默认跟随配置，配置留空则跟随系统)")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="转写一批录音，与实时记录合并")
    r.add_argument("files", nargs="+", help="MP4/MP3/M4A/WAV 等音频文件")
    r.add_argument("--whisper-model", default="", help="识别模型目录(优先于配置)")
    r.add_argument("--delete-source", action="store_true", help="内容完整写进笔记的录音，处理完即删除")
    r.add_argument("--no-anchor", action="store_true", help="不用实时记录校正录音笔时钟")
    r.add_argument("--no-sleep-guard", action="store_true", help="处理期间允许系统休眠")
    r.add_argument("--start-time", default="", help="指定单个文件的开始时刻 'YYYY-MM-DD HH:MM:SS'")
    r.add_argument("--min-cluster-sec", type=float, default=15.0, help="陌生人累计说满这么多秒才单独编号")
    r.add_argument("--known-threshold", type=float, default=0.54, help="单句认作熟人的相似度")
    r.add_argument("--self-threshold", type=float, default=0.52, help="单句认作本人的相似度")
    r.add_argument("--quiet", action="store_true", help="只输出最终结果")
    r.set_defaults(func=cmd_run)

    es = sub.add_parser("enroll-self", help="从录音登记本人或熟人的声纹")
    es.add_argument("audio", help="15-30 秒清晰语音")
    es.add_argument("--name", default=SELF_SPEAKER_NAME, help="姓名，默认本人")
    es.add_argument("--sync-ecapa", action="store_true", help="登记本人时一并更新实时声纹门")
    es.set_defaults(func=cmd_enroll_self)

    sub.add_parser("speakers", help="列出声纹名录").set_defaults(func=cmd_speakers)

    rc = sub.add_parser("rename-contact", help="给名录里的人改名(与已有的人重名时合并)")
    rc.add_argument("--id", dest="speaker_id", required=True)
    rc.add_argument("--to", dest="to_name", required=True)
    rc.set_defaults(func=cmd_rename_contact)

    ds = sub.add_parser("delete-speaker", help="从名录删除一个人")
    ds.add_argument("--id", dest="speaker_id", required=True)
    ds.set_defaults(func=cmd_delete_speaker)

    rn = sub.add_parser("rename", help="给某天笔记里的说话人起名，并记住声音")
    rn.add_argument("--date", required=True, help="YYYY-MM-DD")
    rn.add_argument("--from", dest="from_id", required=True, help="说话人编号，如 cluster:A")
    rn.add_argument("--to", dest="to_name", required=True, help="姓名")
    rn.add_argument("--no-enroll", action="store_true", help="只改笔记，不记住声音")
    rn.add_argument("--as-self", action="store_true", help="归为本人")
    rn.set_defaults(func=cmd_rename)

    hd = sub.add_parser("hide", help="在某天笔记里收起或恢复一个说话人")
    hd.add_argument("--date", required=True, help="YYYY-MM-DD")
    hd.add_argument("--speaker", required=True, help="说话人编号")
    hd.add_argument("--unhide", action="store_true", help="恢复显示")
    hd.set_defaults(func=cmd_hide)

    cal = sub.add_parser("recalibrate", help="改正某段录音的开始时刻，不重新识别")
    cal.add_argument("--date", required=True, help="它现在所在的日期 YYYY-MM-DD")
    cal.add_argument("--file-id", required=True, help="录音的内容指纹")
    cal.add_argument("--start", required=True, help="真实开始时刻 'YYYY-MM-DD HH:MM:SS'")
    cal.set_defaults(func=cmd_recalibrate)

    sub.add_parser("ensure-models", help="下载并校验分声模型").set_defaults(func=cmd_ensure_models)
    sv = sub.add_parser("ensure-sensevoice", help="下载并校验 SenseVoice 识别模型")
    sv.add_argument("--dest", default="", help="目标目录")
    sv.set_defaults(func=cmd_ensure_sensevoice)
    return p


def _reason(e: BaseException) -> str:
    return str(e.args[0]) if isinstance(e, KeyError) and e.args else str(e) or type(e).__name__


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except Exception as e:
        if not isinstance(e, WorkerError):
            traceback.print_exc()
        print(f"{ERROR_MARK}{_reason(e)}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
