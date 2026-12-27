#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 pyav(av)/ffmpeg(流式解码)、silero-vad(去空白)、sherpa-onnx(Pyannote 3.0+CAM++)、
         mlx-whisper(本地转写)、soundfile/wave、sqlite3；依赖同包 models/media_time/voiceprint_db/align_merge
[OUTPUT]: 对外提供 PipelineConfig、PipelineOutput、GoldenClip、BatchPipeline、
          compact_speech_regions / map_compact_to_original / fast_file_fingerprint
[POS]: voicelog/diarize 的离线核心执行管线。负责流式分窗解码 → 去空白静音 → 说话人边界切分 →
       CAM++ 中文声纹提取 → 熟人优先 + 全天未知人 AHC 聚类 → 黄金 3-6s 切片提取 → MLX Whisper 批转写与断点续跑。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
import wave
from dataclasses import dataclass, field
import sys
from pathlib import Path
from typing import Any, Callable, Iterator

import numpy as np

_VOICELOG_PARENT = str(Path(__file__).resolve().parent.parent)
if _VOICELOG_PARENT not in sys.path:
    sys.path.insert(0, _VOICELOG_PARENT)
from text_polish import apply_replace_rules, apply_terms, polish_transcript  # noqa: E402

from .align_merge import OfflineTurn, SELF_LABEL
from .media_time import BJ_TZ_NAME, TimeResolution, resolve_media_time
from .models import ensure_diarize_models
from .voiceprint_db import (
    DEFAULT_MODEL_TAG,
    SELF_SPEAKER_ID,
    VoiceprintDB,
    cluster_unknown_embeddings,
    normalize_embedding,
)

SR = 16000


@dataclass
class PipelineConfig:
    """离线批处理管线参数配置。"""
    whisper_model: str
    models_dir: Path | None = None
    checkpoint_db: Path | None = None
    clips_dir: Path | None = None
    language: str = "zh"
    initial_prompt: str = ""
    replace_rules: dict[str, str] = field(default_factory=dict)
    terms: list[str] = field(default_factory=list)
    drop_phrases: list[str] = field(default_factory=list)
    tz_name: str = BJ_TZ_NAME
    window_sec: float = 1800.0            # 30 分钟流式分窗，峰值内存严控 < 4GB
    window_overlap_sec: float = 10.0      # 窗口重叠防跨窗截句
    vad_threshold: float = 0.50
    min_speech_ms: int = 300
    min_silence_ms: int = 500
    min_rms_dbfs: float = -52.0           # 剔除纯底噪空段
    min_embed_sec: float = 0.80           # 短于此的极短叹词借邻近归属
    max_turn_sec: float = 28.0            # 防止超长段触发 Whisper 上下文退化
    known_threshold: float = 0.54
    self_threshold: float = 0.52
    cluster_known_threshold: float = 0.50
    cluster_self_threshold: float = 0.48
    known_margin: float = 0.07
    cluster_sim_threshold: float = 0.55
    min_cluster_sec: float = 15.0
    clips_per_speaker: int = 3
    num_threads: int = max(4, min(8, os.cpu_count() or 4))


@dataclass(frozen=True)
class GoldenClip:
    """为早起 3 秒试听命名挑选的代表性清晰切片。"""
    speaker_id: str
    speaker_label: str
    clip_path: str
    file_id: str
    rel_start: float
    rel_end: float
    duration: float
    score: float


@dataclass
class FilePipelineSummary:
    file_id: str
    source_path: str
    time_resolution: TimeResolution
    raw_duration_sec: float
    speech_duration_sec: float
    turn_count: int


@dataclass
class PipelineOutput:
    turns: list[OfflineTurn]
    files: list[FilePipelineSummary]
    clusters: dict[str, dict[str, Any]]
    clips: list[GoldenClip]
    turn_embeddings: dict[str, list[float]] = field(default_factory=dict)


def fast_file_fingerprint(path: Path | str) -> str:
    """头+中+尾各 64KB + 字节长度的快速内容指纹，2GB 文件 < 5ms 完成去重。"""
    p = Path(path)
    st = p.stat()
    h = hashlib.sha256()
    h.update(str(st.st_size).encode("ascii"))
    chunk = 65536
    with p.open("rb") as f:
        h.update(f.read(chunk))
        if st.st_size > chunk * 2:
            f.seek(st.st_size // 2)
            h.update(f.read(chunk))
        if st.st_size > chunk:
            f.seek(max(0, st.st_size - chunk))
            h.update(f.read(chunk))
    return h.hexdigest()[:16]


def rms_dbfs(wav: np.ndarray) -> float:
    if wav.size == 0:
        return -120.0
    rms = float(np.sqrt(np.mean(np.square(wav, dtype=np.float64))))
    return float(20.0 * np.log10(max(rms, 1e-6)))


# ---------------------------------------------------------------------------
#  纯逻辑：语音段压缩与原时间轴映射（把 30m 含空白音频压成紧凑人声流）
# ---------------------------------------------------------------------------
def compact_speech_regions(
    wav: np.ndarray,
    speech_regions: list[tuple[int, int]],
    *,
    sr: int = SR,
    gap_sec: float = 0.6,
    min_rms: float = -52.0,
) -> tuple[np.ndarray, list[dict[str, float]]]:
    """把 VAD 检出的有效语音区间拼成紧凑 1D 波形，返回 (紧凑波形, 偏移映射表)。
    映射表每项记录 compact_start/compact_end → orig_start/orig_end(秒)，保证 0 误差反算真实时间。"""
    if not speech_regions or wav.size == 0:
        return np.zeros(0, dtype=np.float32), []

    gap = np.zeros(int(gap_sec * sr), dtype=np.float32)
    pieces: list[np.ndarray] = []
    mapping: list[dict[str, float]] = []
    cursor = 0

    for s, e in speech_regions:
        s_clamped = max(0, min(int(s), wav.size))
        e_clamped = max(s_clamped, min(int(e), wav.size))
        seg = wav[s_clamped:e_clamped]
        if seg.size < int(0.15 * sr):
            continue
        if rms_dbfs(seg) < min_rms:
            continue
        if pieces and gap.size > 0:
            pieces.append(gap)
            cursor += gap.size
        c_start = cursor
        c_end = cursor + seg.size
        pieces.append(seg)
        mapping.append(
            {
                "compact_start": c_start / sr,
                "compact_end": c_end / sr,
                "orig_start": s_clamped / sr,
                "orig_end": e_clamped / sr,
            }
        )
        cursor = c_end

    if not pieces:
        return np.zeros(0, dtype=np.float32), []
    return np.concatenate(pieces).astype(np.float32, copy=False), mapping


def map_compact_to_original(
    c_start: float,
    c_end: float,
    mapping: list[dict[str, float]],
) -> list[tuple[float, float]]:
    """将紧凑波形上的时间区间精确反投射回原窗口时间轴(跨沉默岛时自动拆分，防跨越数十分钟空白)。"""
    out: list[tuple[float, float]] = []
    for item in mapping:
        ov_s = max(c_start, item["compact_start"])
        ov_e = min(c_end, item["compact_end"])
        if ov_e - ov_s < 0.15:
            continue
        orig_s = item["orig_start"] + (ov_s - item["compact_start"])
        orig_e = item["orig_start"] + (ov_e - item["compact_start"])
        out.append((orig_s, orig_e))
    return out


# ---------------------------------------------------------------------------
#  后处理清洗（复用言壤现行纠错与幻觉过滤契约，零 rumps/Cocoa 副作用）
# ---------------------------------------------------------------------------
_DEFAULT_JUNK = {
    "谢谢观看", "感谢观看", "谢谢收看", "感谢收看", "字幕由amaraorg社区提供",
    "请不吝点赞订阅转发打赏支持明镜与点点栏目", "由amaraorg社群提供的字幕",
    "请订阅频道", "字幕制作", "thankyouforwatching", "thanksforwatching",
}


def _norm_junk(s: str) -> str:
    return re.sub(r"[\s\W_]+", "", (s or "").lower())


def _is_looped(text: str) -> bool:
    s = _norm_junk(text)
    if len(s) < 6:
        return False
    if len(set(s)) <= 2 and len(s) >= 6:
        return True
    for k in range(1, min(8, len(s) // 4 + 1)):
        pat = s[:k]
        if pat * (len(s) // k) == s[: k * (len(s) // k)] and len(s) // k >= 4:
            return True
    return False


def is_junk_text(text: str, extra_phrases: list[str] | None = None) -> bool:
    s = _norm_junk(text)
    if not s:
        return True
    if _is_looped(text):
        return True
    if s in _DEFAULT_JUNK:
        return True
    for p in extra_phrases or []:
        pn = _norm_junk(p)
        if pn and (s == pn or (len(pn) >= 6 and pn in s)):
            return True
    return False


# ---------------------------------------------------------------------------
#  SQLite 断点续跑检查点存储
# ---------------------------------------------------------------------------
class CheckpointStore:
    """持久化窗口切分结果与已转写句段，保障 16-20h 夜间任务中断后秒级断点续跑。"""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS window_done (
                    file_id TEXT NOT NULL,
                    win_idx INTEGER NOT NULL,
                    speech_sec REAL NOT NULL,
                    turns_json TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (file_id, win_idx)
                );
                CREATE TABLE IF NOT EXISTS asr_done (
                    turn_id TEXT PRIMARY KEY,
                    file_id TEXT NOT NULL,
                    text TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.db_path), timeout=15.0)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode = WAL")
        return c

    def get_window(self, file_id: str, win_idx: int) -> tuple[float, list[dict]] | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT speech_sec, turns_json FROM window_done WHERE file_id = ? AND win_idx = ?",
                (file_id, win_idx),
            ).fetchone()
            if not row:
                return None
            return float(row["speech_sec"]), json.loads(row["turns_json"])

    def save_window(self, file_id: str, win_idx: int, speech_sec: float, turns: list[dict]) -> None:
        with self._conn() as c:
            c.execute(
                """
                INSERT OR REPLACE INTO window_done(file_id, win_idx, speech_sec, turns_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (file_id, win_idx, float(speech_sec), json.dumps(turns, ensure_ascii=False), time.time()),
            )

    def load_asr_map(self, file_id: str) -> dict[str, str]:
        with self._conn() as c:
            rows = c.execute("SELECT turn_id, text FROM asr_done WHERE file_id = ?", (file_id,)).fetchall()
            return {str(r["turn_id"]): str(r["text"]) for r in rows}

    def save_asr_batch(self, file_id: str, items: list[tuple[str, str]]) -> None:
        if not items:
            return
        now = time.time()
        with self._conn() as c:
            c.executemany(
                "INSERT OR REPLACE INTO asr_done(turn_id, file_id, text, updated_at) VALUES (?, ?, ?, ?)",
                [(tid, file_id, txt, now) for tid, txt in items],
            )


# ---------------------------------------------------------------------------
#  流式解码与切片提取（PyAV 优先，FFmpeg 兜底）
# ---------------------------------------------------------------------------
def iter_audio_windows(
    path: Path | str,
    *,
    window_sec: float = 1800.0,
    overlap_sec: float = 10.0,
    sr: int = SR,
) -> Iterator[tuple[int, float, np.ndarray]]:
    """流式解码任意 MP4/MP3/M4A/WAV 为 16kHz 单声道 float32，按固定窗口产出，内存 O(window_sec)。"""
    p = Path(path)
    win_samples = int(window_sec * sr)
    ov_samples = int(overlap_sec * sr)
    step_samples = max(sr, win_samples - ov_samples)

    buf = np.zeros(0, dtype=np.float32)
    win_idx = 0
    stream_pos = 0  # buf[0] 对应原音频的采样点位置

    def _emit_ready() -> Iterator[tuple[int, float, np.ndarray]]:
        nonlocal buf, win_idx, stream_pos
        while buf.size >= win_samples:
            chunk = buf[:win_samples].copy()
            yield win_idx, stream_pos / sr, chunk
            win_idx += 1
            buf = buf[step_samples:]
            stream_pos += step_samples

    try:
        import av

        with av.open(str(p)) as container:
            audio_streams = [s for s in container.streams if s.type == "audio"]
            if not audio_streams:
                return
            stream = audio_streams[0]
            resampler = av.audio.resampler.AudioResampler(format="fltp", layout="mono", rate=sr)
            pending: list[np.ndarray] = []
            pending_len = 0

            for frame in container.decode(stream):
                for rf in resampler.resample(frame):
                    arr = rf.to_ndarray().reshape(-1).astype(np.float32, copy=False)
                    if arr.size:
                        pending.append(arr)
                        pending_len += arr.size
                if buf.size + pending_len >= win_samples:
                    buf = np.concatenate([buf, *pending]) if buf.size else np.concatenate(pending)
                    pending.clear()
                    pending_len = 0
                    yield from _emit_ready()

            for rf in resampler.resample(None):
                arr = rf.to_ndarray().reshape(-1).astype(np.float32, copy=False)
                if arr.size:
                    pending.append(arr)
                    pending_len += arr.size
            if pending:
                buf = np.concatenate([buf, *pending]) if buf.size else np.concatenate(pending)
                yield from _emit_ready()
    except Exception:
        # 兜底：FFmpeg 子进程管道解码（覆盖极少数 PyAV 异常容器）
        cmd = [
            "ffmpeg", "-v", "error", "-i", str(p),
            "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "pipe:1",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert proc.stdout is not None
        block_bytes = sr * 10 * 4
        try:
            while True:
                raw = proc.stdout.read(block_bytes)
                if not raw:
                    break
                arr = np.frombuffer(raw, dtype="<f4")
                if arr.size:
                    buf = np.concatenate([buf, arr]) if buf.size else arr.copy()
                    yield from _emit_ready()
        finally:
            proc.stdout.close()
            proc.wait()

    if buf.size >= int(0.3 * sr):
        yield win_idx, stream_pos / sr, buf.copy()


def extract_audio_slice(path: Path | str, start_sec: float, end_sec: float, sr: int = SR) -> np.ndarray:
    """精确抽取原文件中指定时间段的 16kHz 单声道 float32（供切片保存与按需转写）。
    优先使用内嵌 PyAV(自带 FFmpeg 库，用户无需安装系统 ffmpeg)；仅当 PyAV 异常且系统存在 ffmpeg 时兜底。"""
    s0 = max(0.0, float(start_sec))
    dur = max(0.1, float(end_sec) - s0)
    e0 = s0 + dur

    try:
        import av

        with av.open(str(path)) as container:
            audio_streams = [s for s in container.streams if s.type == "audio"]
            if not audio_streams:
                return np.zeros(0, dtype=np.float32)
            stream = audio_streams[0]
            tb = float(stream.time_base) if stream.time_base is not None else 0.0
            in_sr = float(stream.rate or sr)

            # 向前多回退 0.6s 执行关键帧/包定位，确保 VBR MP3/AAC 不会漏掉切片起首
            seek_sec = max(0.0, s0 - 0.6)
            if seek_sec > 0.0:
                try:
                    container.seek(int(seek_sec * av.time_base), backward=True, any_frame=False)
                except Exception:
                    container.seek(0)

            resampler = av.audio.resampler.AudioResampler(format="fltp", layout="mono", rate=sr)
            pieces: list[np.ndarray] = []
            cursor_sec = seek_sec

            for frame in container.decode(stream):
                if frame.pts is not None and tb > 0:
                    f_start = float(frame.pts) * tb
                else:
                    f_start = cursor_sec
                f_dur = (frame.samples / in_sr) if frame.samples else 0.0
                f_end = f_start + f_dur
                cursor_sec = f_end

                if f_end <= s0:
                    continue
                if f_start >= e0 + 0.05:
                    break

                for rf in resampler.resample(frame):
                    arr = rf.to_ndarray().reshape(-1).astype(np.float32, copy=False)
                    if arr.size == 0:
                        continue
                    rf_dur = arr.size / float(sr)
                    rf_start = f_start
                    rf_end = rf_start + rf_dur
                    lo = max(0, int(round((s0 - rf_start) * sr))) if rf_start < s0 else 0
                    hi = min(arr.size, int(round((e0 - rf_start) * sr))) if rf_end > e0 else arr.size
                    if hi > lo:
                        pieces.append(arr[lo:hi].copy())

            for rf in resampler.resample(None):
                arr = rf.to_ndarray().reshape(-1).astype(np.float32, copy=False)
                if arr.size:
                    pieces.append(arr.copy())

            if not pieces:
                return np.zeros(0, dtype=np.float32)
            merged = np.concatenate(pieces)
            max_samples = int(round(dur * sr)) + int(0.05 * sr)
            if merged.size > max_samples:
                merged = merged[:max_samples]
            return merged.astype(np.float32, copy=False)
    except Exception:
        pass

    import shutil
    ff = shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("音频解码失败，请确认文件格式有效未损坏")
    cmd = [
        ff, "-v", "error",
        "-ss", f"{s0:.3f}",
        "-t", f"{dur:.3f}",
        "-i", str(path),
        "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "pipe:1",
    ]
    out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL)
    return np.frombuffer(out, dtype="<f4").copy()


def write_wav_16k(dest: Path, wav: np.ndarray, sr: int = SR) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    pcm = np.clip(wav * 32767.0, -32768, 32767).astype("<i2")
    with wave.open(str(dest), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


# ---------------------------------------------------------------------------
#  模型封装器（懒加载，确保单元测试 import 零重副作用）
# ---------------------------------------------------------------------------
class SherpaDiarizer:
    """封装 sherpa-onnx 的 Pyannote 3.0 说话人分割与达摩院 CAM++ 512 维声纹提取。"""

    def __init__(self, models_dir: Path | str | None = None, num_threads: int = 4):
        paths = ensure_diarize_models(models_dir)
        self.seg_path = str(paths["segmentation"])
        self.emb_path = str(paths["embedding"])
        self.num_threads = int(num_threads)
        self._sd = None
        self._extractor = None

    def _ensure_loaded(self) -> None:
        if self._sd is not None:
            return
        import sherpa_onnx as so

        seg_cfg = so.OfflineSpeakerSegmentationModelConfig(
            pyannote=so.OfflineSpeakerSegmentationPyannoteModelConfig(model=self.seg_path),
            num_threads=self.num_threads,
            provider="cpu",
        )
        emb_cfg = so.SpeakerEmbeddingExtractorConfig(
            model=self.emb_path,
            num_threads=self.num_threads,
            provider="cpu",
        )
        # 窗口内局部聚类只用于同窗合并，最终跨全天聚类由 VoiceprintDB + AHC 统一接管
        sd_cfg = so.OfflineSpeakerDiarizationConfig(
            segmentation=seg_cfg,
            embedding=emb_cfg,
            clustering=so.FastClusteringConfig(num_clusters=-1, threshold=0.5),
            min_duration_on=0.3,
            min_duration_off=0.4,
        )
        self._sd = so.OfflineSpeakerDiarization(sd_cfg)
        self._extractor = so.SpeakerEmbeddingExtractor(emb_cfg)

    def segment_window(self, wav_16k: np.ndarray) -> list[dict[str, Any]]:
        """对一段紧凑 16kHz 音频跑 Pyannote 3.0，返回 [{start, end, local_speaker}]。"""
        self._ensure_loaded()
        if wav_16k.size < int(0.3 * SR):
            return []
        res = self._sd.process(np.ascontiguousarray(wav_16k, dtype=np.float32))
        segs = res.sort_by_start_time()
        return [
            {"start": float(s.start), "end": float(s.end), "local_speaker": int(s.speaker)}
            for s in segs
            if float(s.end) - float(s.start) >= 0.25
        ]

    def extract_embedding(self, wav_16k: np.ndarray) -> np.ndarray:
        """提取达摩院 CAM++ 512 维 L2 归一化声纹向量。"""
        self._ensure_loaded()
        stream = self._extractor.create_stream()
        stream.accept_waveform(SR, np.ascontiguousarray(wav_16k, dtype=np.float32).tolist())
        stream.input_finished()
        if not self._extractor.is_ready(stream):
            return np.zeros(0, dtype=np.float32)
        emb = np.asarray(self._extractor.compute(stream), dtype=np.float32)
        return normalize_embedding(emb)


def _default_vad_segments(wav: np.ndarray, threshold: float, min_speech_ms: int, min_silence_ms: int) -> list[tuple[int, int]]:
    import torch
    from silero_vad import get_speech_timestamps, load_silero_vad

    if not hasattr(_default_vad_segments, "_model"):
        _default_vad_segments._model = load_silero_vad()  # type: ignore[attr-defined]
    model = _default_vad_segments._model  # type: ignore[attr-defined]
    tensor = torch.from_numpy(np.ascontiguousarray(wav, dtype=np.float32))
    ts = get_speech_timestamps(
        tensor,
        model,
        sampling_rate=SR,
        threshold=threshold,
        min_speech_duration_ms=min_speech_ms,
        min_silence_duration_ms=min_silence_ms,
        speech_pad_ms=150,
    )
    return [(int(t["start"]), int(t["end"])) for t in ts]


def _default_asr_transcribe(wav: np.ndarray, cfg: PipelineConfig) -> str:
    """自动识别模型目录类型：SenseVoice ONNX 走 sherpa-onnx，其余走 MLX Whisper。"""
    import transcribe_sensevoice

    if transcribe_sensevoice.sensevoice_ready(cfg.whisper_model):
        res = transcribe_sensevoice.transcribe(
            wav,
            path_or_hf_repo=cfg.whisper_model,
            language=cfg.language or "auto",
        )
        return (res.get("text") or "").strip()

    import mlx_whisper

    res = mlx_whisper.transcribe(
        np.ascontiguousarray(wav, dtype=np.float32),
        path_or_hf_repo=cfg.whisper_model,
        language=cfg.language or None,
        initial_prompt=cfg.initial_prompt or None,
        condition_on_previous_text=False,
    )
    return (res.get("text") or "").strip()


def _merge_adjacent_local_turns(raw_turns: list[dict], max_gap_sec: float = 0.6, max_turn_sec: float = 28.0) -> list[dict]:
    """合并同一局部说话人紧邻碎片，同时限制单句上限防 Whisper 长句退化。"""
    if not raw_turns:
        return []
    raw_turns.sort(key=lambda t: (t["rel_start"], t["rel_end"]))
    merged: list[dict] = []
    for t in raw_turns:
        if (
            merged
            and merged[-1]["local_speaker"] == t["local_speaker"]
            and (t["rel_start"] - merged[-1]["rel_end"]) <= max_gap_sec
            and (t["rel_end"] - merged[-1]["rel_start"]) <= max_turn_sec
        ):
            merged[-1]["rel_end"] = max(merged[-1]["rel_end"], t["rel_end"])
        else:
            merged.append(dict(t))
    return merged


# ---------------------------------------------------------------------------
#  主批处理管线
# ---------------------------------------------------------------------------
class BatchPipeline:
    """多文件离线声纹分离与转写主调度器（支持依赖注入以做高速确定性测试）。"""

    def __init__(
        self,
        cfg: PipelineConfig,
        voiceprint_db: VoiceprintDB,
        *,
        diarizer: Any | None = None,
        vad_fn: Callable[[np.ndarray, float, int, int], list[tuple[int, int]]] | None = None,
        asr_fn: Callable[[np.ndarray, PipelineConfig], str] | None = None,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.cfg = cfg
        self.db = voiceprint_db
        self._diarizer = diarizer
        self._vad_fn = vad_fn or _default_vad_segments
        self._asr_fn = asr_fn or _default_asr_transcribe
        self._progress = progress_cb
        self._ckpt = CheckpointStore(cfg.checkpoint_db) if cfg.checkpoint_db else None

    def _emit(self, stage: str, pct: float, detail: str = "") -> None:
        if self._progress:
            self._progress({"stage": stage, "pct": round(min(1.0, max(0.0, pct)), 4), "detail": detail})

    def _get_diarizer(self) -> Any:
        if self._diarizer is None:
            self._diarizer = SherpaDiarizer(self.cfg.models_dir, num_threads=self.cfg.num_threads)
        return self._diarizer

    def process_files(
        self,
        paths: list[Path | str],
        *,
        time_overrides: dict[str, float] | None = None,
    ) -> PipelineOutput:
        """端到端处理一批音频文件：流式切分+声纹 → 跨全天聚类 → 黄金切片 → 批转写。"""
        diarizer = self._get_diarizer()
        file_entries: list[dict[str, Any]] = []
        all_raw_turns: list[dict[str, Any]] = []

        # ── 阶段 1–3：逐文件流式解码 + VAD 去空白 + Pyannote 切分 + CAM++ 提取 ──
        total_files = max(1, len(paths))
        for f_idx, raw_path in enumerate(paths):
            p = Path(raw_path).resolve()
            fid = fast_file_fingerprint(p)
            tres = resolve_media_time(p, tz_name=self.cfg.tz_name)
            if time_overrides and (str(p) in time_overrides or fid in time_overrides):
                ov = time_overrides.get(str(p), time_overrides.get(fid))
                assert ov is not None
                tres = TimeResolution(
                    start_epoch=float(ov),
                    duration_sec=tres.duration_sec,
                    source="manual",
                    confidence="high",
                    raw_candidates=tres.raw_candidates,
                )

            self._emit("diarize", f_idx / total_files * 0.45, f"解码与声纹切分：{p.name}")
            file_speech_sec = 0.0
            file_turns: list[dict[str, Any]] = []
            max_end = tres.duration_sec

            for win_idx, win_start, wav in iter_audio_windows(
                p, window_sec=self.cfg.window_sec, overlap_sec=self.cfg.window_overlap_sec
            ):
                win_dur = wav.size / SR
                max_end = max(max_end, win_start + win_dur)
                cached = self._ckpt.get_window(fid, win_idx) if self._ckpt else None
                if cached is not None:
                    speech_sec, win_turns = cached
                    file_speech_sec += speech_sec
                    file_turns.extend(win_turns)
                    continue

                regions = self._vad_fn(wav, self.cfg.vad_threshold, self.cfg.min_speech_ms, self.cfg.min_silence_ms)
                compacted, mapping = compact_speech_regions(wav, regions, min_rms=self.cfg.min_rms_dbfs)
                speech_sec = sum(m["orig_end"] - m["orig_start"] for m in mapping)
                file_speech_sec += speech_sec

                win_turns: list[dict[str, Any]] = []
                if compacted.size >= int(0.3 * SR):
                    py_segs = diarizer.segment_window(compacted)
                    # 若 Pyannote 在极端短窗未切出段但 VAD 明确有语音，回退为单说话人区间
                    if not py_segs:
                        py_segs = [{"start": 0.0, "end": compacted.size / SR, "local_speaker": 0}]

                    projected: list[dict[str, Any]] = []
                    for s in py_segs:
                        for orig_s, orig_e in map_compact_to_original(s["start"], s["end"], mapping):
                            rel_s = win_start + orig_s
                            rel_e = win_start + orig_e
                            # 重叠区归属裁决：只收中点落在非重叠核心区的片段，避免跨窗重复
                            mid = 0.5 * (rel_s + rel_e)
                            core_start = win_start + (self.cfg.window_overlap_sec * 0.5 if win_idx > 0 else 0.0)
                            if mid < core_start:
                                continue
                            projected.append(
                                {
                                    "rel_start": round(rel_s, 3),
                                    "rel_end": round(rel_e, 3),
                                    "local_speaker": int(s["local_speaker"]),
                                }
                            )

                    merged_local = _merge_adjacent_local_turns(
                        projected, max_gap_sec=0.6, max_turn_sec=self.cfg.max_turn_sec
                    )
                    for idx_t, t in enumerate(merged_local):
                        s_i = max(0, int((t["rel_start"] - win_start) * SR))
                        e_i = min(wav.size, int((t["rel_end"] - win_start) * SR))
                        seg_wav = wav[s_i:e_i]
                        dur = seg_wav.size / SR
                        if dur < 0.25:
                            continue
                        emb_list: list[float] = []
                        if dur >= self.cfg.min_embed_sec:
                            emb = diarizer.extract_embedding(seg_wav)
                            if emb.size > 0:
                                emb_list = emb.tolist()
                        win_turns.append(
                            {
                                "turn_id": f"{fid}-w{win_idx}-t{idx_t}",
                                "file_id": fid,
                                "source_path": str(p),
                                "win_idx": win_idx,
                                "rel_start": t["rel_start"],
                                "rel_end": t["rel_end"],
                                "duration": round(dur, 3),
                                "rms": round(rms_dbfs(seg_wav), 2),
                                "local_speaker": t["local_speaker"],
                                "embedding": emb_list,
                                "start_epoch": tres.start_epoch,
                            }
                        )

                if self._ckpt:
                    self._ckpt.save_window(fid, win_idx, speech_sec, win_turns)
                file_turns.extend(win_turns)

            file_entries.append(
                {
                    "summary": FilePipelineSummary(
                        file_id=fid,
                        source_path=str(p),
                        time_resolution=tres,
                        raw_duration_sec=round(max_end, 2),
                        speech_duration_sec=round(file_speech_sec, 2),
                        turn_count=len(file_turns),
                    ),
                    "path": p,
                }
            )
            all_raw_turns.extend(file_turns)

        if not all_raw_turns:
            return PipelineOutput(
                turns=[],
                files=[f["summary"] for f in file_entries],
                clusters={},
                clips=[],
            )

        # ── 阶段 4：全局说话人解析（熟人优先锁定 → 未知人全天 AHC 聚类 → 短句邻近继承）──
        self._emit("cluster", 0.50, f"全天声纹匹配与聚类（共 {len(all_raw_turns)} 句）")
        profiles = self.db.load_profiles(model_tag=DEFAULT_MODEL_TAG)

        unknown_turn_indices: list[int] = []
        unknown_embs: list[np.ndarray] = []
        unknown_durs: list[float] = []

        for idx, t in enumerate(all_raw_turns):
            emb_raw = t["embedding"]
            if not emb_raw:
                t["speaker_id"] = None
                t["speaker_label"] = None
                t["confidence"] = 0.0
                t["is_self"] = False
                continue
            vec = normalize_embedding(np.asarray(emb_raw, dtype=np.float32))
            match = self.db.identify(
                vec,
                model_tag=DEFAULT_MODEL_TAG,
                threshold=self.cfg.known_threshold,
                self_threshold=self.cfg.self_threshold,
                margin=self.cfg.known_margin,
                profiles=profiles,
            )
            if match.matched and match.speaker_id and match.name:
                t["speaker_id"] = match.speaker_id
                t["speaker_label"] = SELF_LABEL if match.role == "self" else match.name
                t["confidence"] = match.score
                t["is_self"] = (match.role == "self" or match.speaker_id == SELF_SPEAKER_ID)
            else:
                unknown_turn_indices.append(idx)
                unknown_embs.append(vec)
                unknown_durs.append(float(t["duration"]))

        cluster_res = cluster_unknown_embeddings(
            unknown_embs,
            unknown_durs,
            sim_threshold=self.cfg.cluster_sim_threshold,
            min_cluster_sec=self.cfg.min_cluster_sec,
        )
        # 阶段 4.5：跨麦克风簇质心复核 —— 单句跨麦声纹易受频响/压缩降分，但全簇平均质心信噪比显著更高；
        # 若收敛簇(≥3句)质心明确命中机主或熟人，则整簇归正，根治换麦/录屏音频误标「说话人 A」。
        cluster_counts: dict[str, int] = {}
        for cid in cluster_res.cluster_ids:
            cluster_counts[cid] = cluster_counts.get(cid, 0) + 1
        cluster_reid: dict[str, tuple[str, str, float, bool]] = {}
        for cid, cent in cluster_res.centroids.items():
            if not cid.startswith("cluster:") or cluster_counts.get(cid, 0) < 2:
                continue
            cmatch = self.db.identify(
                cent,
                model_tag=DEFAULT_MODEL_TAG,
                threshold=self.cfg.cluster_known_threshold,
                self_threshold=self.cfg.cluster_self_threshold,
                margin=self.cfg.known_margin,
                profiles=profiles,
            )
            if cmatch.matched and cmatch.speaker_id and cmatch.name:
                is_me = (cmatch.role == "self" or cmatch.speaker_id == SELF_SPEAKER_ID)
                label = SELF_LABEL if is_me else cmatch.name
                cluster_reid[cid] = (cmatch.speaker_id, label, cmatch.score, is_me)

        for pos, turn_idx in enumerate(unknown_turn_indices):
            cid = cluster_res.cluster_ids[pos]
            if cid in cluster_reid:
                sp_id, sp_label, sp_score, is_me = cluster_reid[cid]
                all_raw_turns[turn_idx]["speaker_id"] = sp_id
                all_raw_turns[turn_idx]["speaker_label"] = sp_label
                all_raw_turns[turn_idx]["confidence"] = sp_score
                all_raw_turns[turn_idx]["is_self"] = is_me
            else:
                all_raw_turns[turn_idx]["speaker_id"] = cid
                all_raw_turns[turn_idx]["speaker_label"] = cluster_res.labels[cid]
                all_raw_turns[turn_idx]["confidence"] = 0.5
                all_raw_turns[turn_idx]["is_self"] = False

        # 解析超短句(< min_embed_sec)：借同文件同局部说话人或 2.5s 邻近归属
        self._resolve_short_turns(all_raw_turns)

        # ── 阶段 5：黄金 3-6 秒代表切片提取（必须在删原音前完成） ──
        self._emit("clips", 0.56, "提取各说话人代表试听切片")
        clips, cluster_meta = self._extract_golden_clips(all_raw_turns, cluster_res.centroids)

        # ── 阶段 6：本地语音批转写 + 检查点续跑 ──
        self._emit("transcribe", 0.60, "本地语音批转写")
        asr_cache_by_file: dict[str, dict[str, str]] = {}
        if self._ckpt:
            for fe in file_entries:
                fid = fe["summary"].file_id
                asr_cache_by_file[fid] = self._ckpt.load_asr_map(fid)

        final_turns: list[OfflineTurn] = []
        turn_embs_out: dict[str, list[float]] = {}
        pending_ckpt: dict[str, list[tuple[str, str]]] = {}
        total_turns = len(all_raw_turns)

        for i, t in enumerate(all_raw_turns):
            fid = t["file_id"]
            tid = t["turn_id"]
            cached_text = asr_cache_by_file.get(fid, {}).get(tid)
            if cached_text is not None:
                raw_text = cached_text
            else:
                seg_wav = extract_audio_slice(t["source_path"], t["rel_start"], t["rel_end"])
                raw_text = self._asr_fn(seg_wav, self.cfg)
                pending_ckpt.setdefault(fid, []).append((tid, raw_text))
                if self._ckpt and len(pending_ckpt[fid]) >= 16:
                    self._ckpt.save_asr_batch(fid, pending_ckpt[fid])
                    pending_ckpt[fid].clear()

            if (i + 1) % 8 == 0 or i + 1 == total_turns:
                self._emit("transcribe", 0.60 + 0.36 * ((i + 1) / total_turns), f"转写 {i + 1}/{total_turns}")

            cleaned = polish_transcript(raw_text.strip(), self.cfg.replace_rules, self.cfg.terms)
            if not cleaned or is_junk_text(cleaned, self.cfg.drop_phrases):
                continue

            abs_ep = float(t["start_epoch"]) + float(t["rel_start"])
            final_turns.append(
                OfflineTurn(
                    id=tid,
                    file_id=fid,
                    rel_start=float(t["rel_start"]),
                    rel_end=float(t["rel_end"]),
                    abs_epoch=abs_ep,
                    speaker_id=str(t["speaker_id"]),
                    speaker_label=str(t["speaker_label"]),
                    text=cleaned,
                    confidence=float(t["confidence"]),
                    is_self=bool(t["is_self"]),
                )
            )
            if t["embedding"]:
                turn_embs_out[tid] = t["embedding"]

        if self._ckpt:
            for fid, batch in pending_ckpt.items():
                if batch:
                    self._ckpt.save_asr_batch(fid, batch)

        self._emit("done", 1.0, f"批处理完成：{len(final_turns)} 句有效对话")
        return PipelineOutput(
            turns=final_turns,
            files=[f["summary"] for f in file_entries],
            clusters=cluster_meta,
            clips=clips,
            turn_embeddings=turn_embs_out,
        )

    @staticmethod
    def _resolve_short_turns(turns: list[dict[str, Any]]) -> None:
        # 先统计同一 (file_id, win_idx, local_speaker) 的多数归属
        majority: dict[tuple[str, int, int], tuple[str, str, bool]] = {}
        votes: dict[tuple[str, int, int], dict[tuple[str, str, bool], float]] = {}
        for t in turns:
            if t["speaker_id"] is None:
                continue
            key = (t["file_id"], t["win_idx"], t["local_speaker"])
            val = (t["speaker_id"], t["speaker_label"], t["is_self"])
            votes.setdefault(key, {})[val] = votes.get(key, {}).get(val, 0.0) + float(t["duration"])
        for key, dist in votes.items():
            majority[key] = max(dist.items(), key=lambda kv: kv[1])[0]

        for idx, t in enumerate(turns):
            if t["speaker_id"] is not None:
                continue
            key = (t["file_id"], t["win_idx"], t["local_speaker"])
            if key in majority:
                sid, lbl, is_self = majority[key]
                t["speaker_id"], t["speaker_label"], t["is_self"] = sid, lbl, is_self
                continue
            # 兜底：找同文件 2.5s 内最近邻已归属句
            best_neighbor = None
            best_gap = 2.5
            for j in (idx - 1, idx + 1):
                if 0 <= j < len(turns) and turns[j]["file_id"] == t["file_id"] and turns[j]["speaker_id"]:
                    gap = min(abs(t["rel_start"] - turns[j]["rel_end"]), abs(turns[j]["rel_start"] - t["rel_end"]))
                    if gap <= best_gap:
                        best_gap = gap
                        best_neighbor = turns[j]
            if best_neighbor:
                t["speaker_id"] = best_neighbor["speaker_id"]
                t["speaker_label"] = best_neighbor["speaker_label"]
                t["is_self"] = best_neighbor["is_self"]
            else:
                t["speaker_id"] = "ambient"
                t["speaker_label"] = "环境人声"
                t["is_self"] = False

    def _extract_golden_clips(
        self,
        turns: list[dict[str, Any]],
        centroids: dict[str, np.ndarray],
    ) -> tuple[list[GoldenClip], dict[str, dict[str, Any]]]:
        """为每个说话人挑选最多 clips_per_speaker 条 2.5-6.5 秒最清晰代表切片并保存。"""
        by_spk: dict[str, list[dict[str, Any]]] = {}
        for t in turns:
            sid = str(t["speaker_id"])
            by_spk.setdefault(sid, []).append(t)

        clips_out: list[GoldenClip] = []
        meta_out: dict[str, dict[str, Any]] = {}

        for sid, group in by_spk.items():
            label = str(group[0]["speaker_label"])
            total_dur = round(sum(float(x["duration"]) for x in group), 2)
            embs = [
                normalize_embedding(np.asarray(x["embedding"], dtype=np.float32))
                for x in group
                if x["embedding"]
            ]
            centroid = centroids.get(sid)
            if centroid is None and embs:
                centroid = normalize_embedding(np.stack(embs, axis=0).mean(axis=0))

            scored: list[tuple[float, dict[str, Any]]] = []
            for x in group:
                if not x["embedding"]:
                    continue
                dur = float(x["duration"])
                # 偏好 2.5–6.5 秒的完整单人句
                dur_bonus = 1.0 if 2.5 <= dur <= 6.5 else (0.75 if 1.5 <= dur <= 10.0 else 0.4)
                vec = normalize_embedding(np.asarray(x["embedding"], dtype=np.float32))
                c_sim = float(vec @ centroid) if centroid is not None else 0.5
                rms_bonus = max(0.0, min(1.0, (float(x["rms"]) + 50.0) / 30.0))
                score = 0.55 * c_sim + 0.30 * dur_bonus + 0.15 * rms_bonus
                scored.append((score, x))

            scored.sort(key=lambda pair: pair[0], reverse=True)
            chosen_clips: list[dict[str, Any]] = []
            # 仅对未知簇及联系人提取试听切片(若配置了 clips_dir)
            if self.cfg.clips_dir and sid != "ambient":
                safe_sid = re.sub(r"[^A-Za-z0-9_\-]+", "_", sid)
                for rank, (sc, x) in enumerate(scored[: self.cfg.clips_per_speaker]):
                    c_start = float(x["rel_start"])
                    c_end = min(float(x["rel_end"]), c_start + 6.0)
                    clip_file = self.cfg.clips_dir / f"{safe_sid}_{rank + 1}.wav"
                    try:
                        wav = extract_audio_slice(x["source_path"], c_start, c_end)
                        write_wav_16k(clip_file, wav)
                        gc = GoldenClip(
                            speaker_id=sid,
                            speaker_label=label,
                            clip_path=str(clip_file),
                            file_id=x["file_id"],
                            rel_start=c_start,
                            rel_end=c_end,
                            duration=round(c_end - c_start, 2),
                            score=round(sc, 4),
                        )
                        clips_out.append(gc)
                        chosen_clips.append(
                            {
                                "clip_path": gc.clip_path,
                                "rel_start": gc.rel_start,
                                "duration": gc.duration,
                                "score": gc.score,
                            }
                        )
                    except Exception:
                        continue

            meta_out[sid] = {
                "speaker_id": sid,
                "label": label,
                "is_self": bool(group[0]["is_self"]),
                "turn_count": len(group),
                "duration_sec": total_dur,
                "clips": chosen_clips,
                "centroid": centroid.tolist() if centroid is not None else [],
            }
        return clips_out, meta_out
