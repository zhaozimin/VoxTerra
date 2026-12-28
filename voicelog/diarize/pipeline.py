#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 numpy；依赖同包 audio_io(解码与取段)、turns(句段几何)、speaker_model(三个听觉模型)、checkpoint(断点)、
         media_time、voiceprint_db、session_store 的声纹编码；依赖上级 asr(识别)、text_polish(判废与纠错)
[OUTPUT]: 对外提供 PipelineConfig、BatchPipeline、PipelineOutput、FilePipelineSummary、GoldenClip
[POS]: voicelog/diarize 的离线主流程：逐文件切出「谁在什么时候说」→ 全部文件一起认人 → 逐文件转写并留试听切片。
       每个文件的录音顺序解码两遍，不来回跳转；一个文件坏了只影响它自己，原因写在该文件的结论里。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import os
import re
import sys
import traceback
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

import numpy as np

_VOICELOG_DIR = str(Path(__file__).resolve().parent.parent)
if _VOICELOG_DIR not in sys.path:
    sys.path.insert(0, _VOICELOG_DIR)
import asr  # noqa: E402
from text_polish import clean_transcript, norm_text  # noqa: E402

from .align_merge import SELF_LABEL, OfflineTurn
from .audio_io import (
    SR,
    AudioUnreadable,
    DecodeReport,
    fast_file_fingerprint,
    iter_audio_windows,
    iter_spans,
    rms_dbfs,
    write_wav_16k,
)
from .checkpoint import CheckpointStore, recipe_of
from .media_time import BJ_TZ_NAME, TimeResolution, resolve_media_time
from .session_store import decode_vec, encode_vec
from .speaker_model import SherpaDiarizer, speech_regions
from .turns import compact_speech_regions, map_compact_to_original, merge_pieces, split_long
from .voiceprint_db import (
    DEFAULT_MODEL_TAG,
    SELF_SPEAKER_ID,
    ContactMatch,
    VoiceprintDB,
    cluster_unknown_embeddings,
    normalize_embedding,
)

AMBIENT_ID, AMBIENT_LABEL = "ambient", "环境人声"
CLIP_SEC = 6.0
CLIP_CANDIDATES = 8                 # 每人先备这么多条，转写后只在有文字的里面挑
MAX_FAILURES_IN_A_ROW = 5           # 连续这么多句都识别报错，说明是模型本身坏了


@dataclass
class PipelineConfig:
    """一次离线处理的全部参数。"""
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
    window_sec: float = 1800.0            # 每次放进内存的音频长度
    vad_threshold: float = 0.50
    min_speech_ms: int = 300
    min_silence_ms: int = 500
    min_rms_dbfs: float = -52.0           # 比这更轻的片段当作底噪
    min_embed_sec: float = 0.80           # 短于此的句子声纹不准，归属借邻近的句子
    max_turn_sec: float = 28.0            # 识别模型一次只认得约 30 秒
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
    """供用户听几秒、认出是谁的试听切片。"""
    speaker_id: str
    speaker_label: str
    clip_path: str
    file_id: str
    rel_start: float
    duration: float
    score: float


@dataclass
class FilePipelineSummary:
    """一个文件的处理结论。problem 与 error 都为空，才说明它的内容完整地变成了文字。"""
    file_id: str
    source_path: str
    time_resolution: TimeResolution
    raw_duration_sec: float
    speech_duration_sec: float
    turn_count: int                       # 得到文字的句数
    problem: str = ""                     # 处理完了，但有内容没解出来或没转成文字
    error: str = ""                       # 整个文件没能处理


@dataclass
class PipelineOutput:
    turns: list[OfflineTurn]
    files: list[FilePipelineSummary]
    clusters: dict[str, dict[str, Any]]
    clips: list[GoldenClip]
    turn_embeddings: dict[str, list[float]] = field(default_factory=dict)


@dataclass
class _Turn:
    """一句话，从切分到得出文字的全过程。"""
    file_id: str
    window: int
    local_speaker: int                    # 只在同一窗内有效的编号
    start: float
    end: float
    rms: float
    voice: np.ndarray                     # 声纹；句子太短时为空
    speaker_id: str = ""
    label: str = ""
    confidence: float = 0.0
    text: str = ""

    @property
    def sec(self) -> float:
        return self.end - self.start

    @property
    def span(self) -> str:
        return f"{round(self.start * 1000)}-{round(self.end * 1000)}"

    @property
    def id(self) -> str:                  # 由它在录音里的位置决定，重新处理同一文件时不变
        return f"{self.file_id}-{self.span}-{self.local_speaker}"

    def assign(self, speaker_id: str, label: str, confidence: float) -> None:
        self.speaker_id, self.label, self.confidence = speaker_id, label, confidence


@dataclass
class _Job:
    """一个文件的处理进展。"""
    path: Path
    size: int = 0
    file_id: str = ""
    override: float | None = None         # 用户指定的开始时刻
    report: DecodeReport = field(default_factory=DecodeReport)
    speech_sec: float = 0.0
    turns: list[_Turn] = field(default_factory=list)
    failed_turns: int = 0
    error: str = ""


class BatchPipeline:
    """多文件离线处理。三个模型与识别函数都可替换，测试不必加载真模型。"""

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
        self._vad_fn = vad_fn or speech_regions
        self._asr_fn = asr_fn or (lambda wav, c: asr.transcribe(wav, c.whisper_model, c.language, c.initial_prompt))
        self._progress = progress_cb
        self._ckpt = CheckpointStore(cfg.checkpoint_db) if cfg.checkpoint_db else None
        self._window_recipe = recipe_of(
            version=1, window=cfg.window_sec, vad=cfg.vad_threshold, speech=cfg.min_speech_ms, silence=cfg.min_silence_ms,
            rms=cfg.min_rms_dbfs, embed=cfg.min_embed_sec, turn=cfg.max_turn_sec, voice=DEFAULT_MODEL_TAG,
        )
        self._text_recipe = recipe_of(model=cfg.whisper_model, language=cfg.language, prompt=cfg.initial_prompt)

    def _emit(self, stage: str, pct: float, detail: str) -> None:
        if self._progress:
            self._progress({"stage": stage, "pct": round(min(1.0, max(0.0, pct)), 4), "detail": detail})

    def process_files(
        self, paths: list[Path | str], *, time_overrides: dict[str, float] | None = None
    ) -> PipelineOutput:
        """处理一批录音。单个文件失败不影响其余；全部失败才抛出异常。"""
        jobs = self._open(paths, time_overrides or {})
        whole = max(1, sum(job.size for job in jobs))
        done = 0
        for job in jobs:
            if not job.error:
                share = (0.03 + 0.47 * done / whole, 0.47 * job.size / whole)
                self._guard(job, lambda j=job, s=share: self._find_turns(j, *s))
                done += job.size

        alive = [job for job in jobs if not job.error]
        turns = [t for job in alive for t in job.turns]
        self._emit("cluster", 0.50, f"辨认说话人（共 {len(turns)} 句）")
        centroids = self._name_speakers(turns) if turns else {}

        candidates = self._clip_candidates(turns, centroids)
        speech = max(1.0, sum(t.sec for t in turns))
        said = 0.0
        audio: dict[str, np.ndarray] = {}
        for job in alive:
            share = (0.52 + 0.44 * said / speech, 0.44 / speech)
            self._guard(job, lambda j=job, s=share: self._write_down(j, candidates, audio, *s))
            said += sum(t.sec for t in job.turns)
        if jobs and all(job.error for job in jobs):
            raise RuntimeError("；".join(dict.fromkeys(f"{job.path.name}：{job.error}" for job in jobs)))

        spoken = [t for job in jobs if not job.error for t in job.turns if t.text]
        clips = self._save_clips(spoken, candidates, audio)
        return self._result(jobs, spoken, centroids, clips)

    # ---------------- 文件级隔离 ----------------
    def _open(self, paths: list[Path | str], overrides: dict[str, float]) -> list[_Job]:
        jobs: list[_Job] = []
        for raw in paths:
            job = _Job(path=Path(raw).resolve())
            jobs.append(job)
            try:
                job.size = job.path.stat().st_size
                job.file_id = fast_file_fingerprint(job.path)
            except OSError as e:
                job.error = f"文件读不出来：{e.strerror or type(e).__name__}"
                continue
            twin = next((j for j in jobs[:-1] if j.file_id == job.file_id), None)
            if twin:
                job.size, job.error = 0, f"与「{twin.path.name}」内容相同，没有重复处理"
            for key in (str(raw), str(job.path), job.file_id):
                job.override = overrides.get(key, job.override)
        return jobs

    @staticmethod
    def _guard(job: _Job, step: Callable[[], None]) -> None:
        try:
            step()
        except _RecognizerBroken:
            raise
        except AudioUnreadable as e:
            job.error = str(e)
        except Exception as e:
            traceback.print_exc()
            job.error = f"处理失败：{e or type(e).__name__}"

    # ---------------- 第一遍解码：谁在什么时候说 ----------------
    def _find_turns(self, job: _Job, base: float, share: float) -> None:
        for idx, origin, wav in iter_audio_windows(job.path, window_sec=self.cfg.window_sec, report=job.report):
            total = job.report.duration_sec or 2 * (origin + wav.size / SR)
            self._emit("diarize", base + share * min(1.0, origin / total), f"辨别人声与说话人：{job.path.name}")
            found = self._ckpt.window(job.file_id, self._window_recipe, idx) if self._ckpt else None
            if not found or found["origin"] != origin or found["samples"] != wav.size:
                found = {"origin": origin, "samples": wav.size, **self._listen(wav, origin)}
                if self._ckpt:
                    self._ckpt.save_window(job.file_id, self._window_recipe, idx, found)
            job.speech_sec += found["speech_sec"]
            job.turns += [
                _Turn(job.file_id, idx, who, start, end, rms, normalize_embedding(decode_vec(voice)))
                for start, end, who, rms, voice in found["turns"]
            ]

    def _listen(self, wav: np.ndarray, origin: float) -> dict[str, Any]:
        """一窗音频 → 人声秒数与各句 (开始, 结束, 窗内编号, 响度, 声纹)，时刻都以整段录音为准。"""
        cfg = self.cfg
        if self._diarizer is None:
            self._diarizer = SherpaDiarizer(cfg.models_dir, num_threads=cfg.num_threads)
        regions = self._vad_fn(wav, cfg.vad_threshold, cfg.min_speech_ms, cfg.min_silence_ms)
        compact, mapping = compact_speech_regions(wav, regions, min_rms=cfg.min_rms_dbfs)
        turns: list[list[Any]] = []
        if mapping:
            segments = self._diarizer.segment_window(compact)
            if not segments:                            # 分不出说话人，但确实有人声：当作一个人
                segments = [{"start": 0.0, "end": compact.size / SR, "local_speaker": 0}]
            pieces = [
                (origin + a, origin + b, int(s["local_speaker"]))
                for s in segments for a, b in map_compact_to_original(s["start"], s["end"], mapping)
            ]
            for whole in merge_pieces(pieces, max_turn_sec=cfg.max_turn_sec):
                for start, end, who in split_long(whole, wav, origin, max_turn_sec=cfg.max_turn_sec):
                    seg = wav[max(0, round((start - origin) * SR)):round((end - origin) * SR)]
                    if seg.size < 0.25 * SR:
                        continue
                    voice = self._diarizer.extract_embedding(seg) if seg.size >= cfg.min_embed_sec * SR else ()
                    turns.append([round(start, 3), round(end, 3), who, round(rms_dbfs(seg), 2), encode_vec(voice)])
        return {"speech_sec": sum(m["orig_end"] - m["orig_start"] for m in mapping), "turns": turns}

    # ---------------- 全部文件一起认人 ----------------
    def _identify(self, voice: np.ndarray, profiles: list[dict], threshold: float, self_threshold: float) -> ContactMatch:
        return self.db.identify(
            voice, threshold=threshold, self_threshold=self_threshold, margin=self.cfg.known_margin, profiles=profiles
        )

    def _name_speakers(self, turns: list[_Turn]) -> dict[str, np.ndarray]:
        """给每一句定说话人：先认名录里的人，其余按声音相近归成「说话人 A/B/C」。返回各人的平均声纹。"""
        cfg = self.cfg
        profiles = self.db.load_profiles(model_tag=DEFAULT_MODEL_TAG)
        strangers: list[_Turn] = []
        for t in turns:
            if not t.voice.size:
                continue
            hit = self._identify(t.voice, profiles, cfg.known_threshold, cfg.self_threshold)
            if hit.matched:
                t.assign(*_known(hit))
            else:
                strangers.append(t)

        groups = cluster_unknown_embeddings(
            [t.voice for t in strangers], [t.sec for t in strangers],
            sim_threshold=cfg.cluster_sim_threshold, min_cluster_sec=cfg.min_cluster_sec,
        )
        # 换了麦克风，单句声纹会差一点而认不出；一个人几句话的平均声纹稳定得多，再认一次
        size = Counter(groups.cluster_ids)
        known: dict[str, tuple[str, str, float]] = {}
        for cid, centroid in groups.centroids.items():
            if cid != AMBIENT_ID and size[cid] >= 2:
                hit = self._identify(centroid, profiles, cfg.cluster_known_threshold, cfg.cluster_self_threshold)
                if hit.matched:
                    known[cid] = _known(hit)
        for t, cid in zip(strangers, groups.cluster_ids):
            t.assign(*known.get(cid, (cid, groups.labels[cid], 0.5)))
        _settle_short_turns(turns)

        by_speaker: dict[str, list[np.ndarray]] = {}
        for t in turns:
            if t.voice.size:
                by_speaker.setdefault(t.speaker_id, []).append(t.voice)
        return {sid: normalize_embedding(np.mean(voices, axis=0)) for sid, voices in by_speaker.items()}

    # ---------------- 第二遍解码：转写与试听切片 ----------------
    def _write_down(
        self, job: _Job, candidates: dict[str, float], audio: dict[str, np.ndarray], base: float, per_sec: float
    ) -> None:
        texts = self._ckpt.texts(job.file_id, self._text_recipe) if self._ckpt else {}
        fresh: dict[str, str] = {}
        todo = sorted((t for t in job.turns if t.span not in texts or t.id in candidates), key=lambda t: t.start)
        streak = 0
        heard = 0.0
        try:
            for n, (t, wav) in enumerate(zip(todo, iter_spans(job.path, [(t.start, t.end) for t in todo])), 1):
                if wav.size < 0.9 * t.sec * SR:         # 第一遍还读得到的内容，这一遍没有了
                    raise AudioUnreadable("处理到一半时文件读不到了，请确认磁盘没有断开")
                if t.id in candidates:
                    audio[t.id] = wav[:int(CLIP_SEC * SR)].copy()
                if t.span not in texts:
                    try:
                        texts[t.span] = fresh[t.span] = self._asr_fn(wav, self.cfg)
                        streak = 0
                    except Exception as e:
                        traceback.print_exc()
                        job.failed_turns += 1
                        streak += 1
                        if streak >= MAX_FAILURES_IN_A_ROW:
                            raise _RecognizerBroken(f"语音识别无法工作：{e or type(e).__name__}") from e
                heard += t.sec
                if n % 8 == 0 or n == len(todo):
                    self._emit("transcribe", base + per_sec * heard, f"转写 {job.path.name}：{n}/{len(todo)} 句")
                if self._ckpt and len(fresh) >= 16:
                    self._ckpt.save_texts(job.file_id, self._text_recipe, fresh)
                    fresh.clear()
        finally:
            if self._ckpt and fresh:
                self._ckpt.save_texts(job.file_id, self._text_recipe, fresh)
        cfg = self.cfg
        for t in job.turns:
            t.text = clean_transcript(texts.get(t.span, ""), cfg.replace_rules, cfg.terms, cfg.drop_phrases)
        _silence_echoes(job.turns)

    def _clip_candidates(self, turns: list[_Turn], centroids: dict[str, np.ndarray]) -> dict[str, float]:
        """每人挑几句最清楚、最像本人、长短合适的作试听备选：{句子 id: 得分}。"""
        if not self.cfg.clips_dir:
            return {}
        ranked: dict[str, list[tuple[float, str]]] = {}
        for t in turns:
            if t.voice.size and t.speaker_id != AMBIENT_ID:
                length = 1.0 if 2.5 <= t.sec <= 6.5 else 0.75 if 1.5 <= t.sec <= 10.0 else 0.4
                loud = max(0.0, min(1.0, (t.rms + 50.0) / 30.0))
                score = 0.55 * float(t.voice @ centroids[t.speaker_id]) + 0.30 * length + 0.15 * loud
                ranked.setdefault(t.speaker_id, []).append((score, t.id))
        return {tid: score for own in ranked.values() for score, tid in sorted(own, reverse=True)[:CLIP_CANDIDATES]}

    def _save_clips(
        self, spoken: list[_Turn], candidates: dict[str, float], audio: dict[str, np.ndarray]
    ) -> list[GoldenClip]:
        clips: list[GoldenClip] = []
        taken: Counter[str] = Counter()
        for t in sorted((t for t in spoken if t.id in audio), key=lambda t: -candidates[t.id]):
            if self.cfg.clips_dir is None or taken[t.speaker_id] >= self.cfg.clips_per_speaker:
                continue
            taken[t.speaker_id] += 1
            name = re.sub(r"[^A-Za-z0-9_\-]+", "_", t.speaker_id)
            path = self.cfg.clips_dir / f"{name}_{taken[t.speaker_id]}.wav"
            write_wav_16k(path, audio[t.id])
            clips.append(GoldenClip(
                speaker_id=t.speaker_id, speaker_label=t.label, clip_path=str(path), file_id=t.file_id,
                rel_start=t.start, duration=round(audio[t.id].size / SR, 2), score=round(candidates[t.id], 4),
            ))
        return clips

    # ---------------- 汇总 ----------------
    def _result(
        self, jobs: list[_Job], spoken: list[_Turn], centroids: dict[str, np.ndarray], clips: list[GoldenClip]
    ) -> PipelineOutput:
        files = [self._summary(job) for job in jobs]
        starts = {f.file_id: f.time_resolution.start_epoch for f in files if not f.error}
        speakers: dict[str, dict[str, Any]] = {}
        for t in spoken:
            info = speakers.setdefault(t.speaker_id, {
                "speaker_id": t.speaker_id, "label": t.label, "is_self": t.speaker_id == SELF_SPEAKER_ID,
                "turn_count": 0, "duration_sec": 0.0,
                "clips": [
                    {"clip_path": c.clip_path, "file_id": c.file_id, "rel_start": c.rel_start,
                     "duration": c.duration, "score": c.score}
                    for c in clips if c.speaker_id == t.speaker_id
                ],
                "centroid": centroids[t.speaker_id].tolist() if t.speaker_id in centroids else [],
            })
            info["turn_count"] += 1
            info["duration_sec"] = round(info["duration_sec"] + t.sec, 2)
        return PipelineOutput(
            turns=[
                OfflineTurn(
                    id=t.id, file_id=t.file_id, rel_start=t.start, rel_end=t.end, abs_epoch=starts[t.file_id] + t.start,
                    speaker_id=t.speaker_id, speaker_label=t.label, text=t.text, confidence=t.confidence,
                    is_self=t.speaker_id == SELF_SPEAKER_ID,
                )
                for t in spoken
            ],
            files=files,
            clusters=speakers,
            clips=clips,
            turn_embeddings={t.id: t.voice.tolist() for t in spoken if t.voice.size},
        )

    def _summary(self, job: _Job) -> FilePipelineSummary:
        # 压缩格式写在文件头里的时长常是估算值，「修改时间 − 时长」推开始时刻时以实际解出的为准
        measured = job.report.decoded_sec if job.report.decoded_sec and not job.report.problem else None
        clock = resolve_media_time(job.path, duration_sec=measured, tz_name=self.cfg.tz_name)
        if job.override is not None:
            clock = replace(clock, start_epoch=float(job.override), source="manual", confidence="high", warning="")
        problems = [job.report.problem] if job.report.problem else []
        if job.failed_turns:
            problems.append(f"有 {job.failed_turns} 句识别出错")
        silent = sum(t.sec for t in job.turns if not t.text)
        total = sum(t.sec for t in job.turns)
        if silent > max(30.0, 0.5 * total):
            problems.append(f"{total / 60:.0f} 分钟人声里有 {silent / 60:.0f} 分钟没能转成文字")
        return FilePipelineSummary(
            file_id=job.file_id,
            source_path=str(job.path),
            time_resolution=clock,
            raw_duration_sec=round(job.report.decoded_sec, 2),
            speech_duration_sec=round(job.speech_sec, 2),
            turn_count=sum(1 for t in job.turns if t.text),
            problem="；".join(problems),
            error=job.error,
        )


class _RecognizerBroken(RuntimeError):
    """识别模型本身无法工作：换哪个文件都一样，整批停下并说明原因。"""


def _known(hit: ContactMatch) -> tuple[str, str, float]:
    if hit.role == "self" or hit.speaker_id == SELF_SPEAKER_ID:
        return SELF_SPEAKER_ID, SELF_LABEL, hit.score
    return str(hit.speaker_id), str(hit.name), hit.score


def _silence_echoes(turns: list[_Turn]) -> None:
    """两人声音重叠处，同一段音频会分到两句里、各转写一遍。大半落在另一句之内的短句，
    如果是同一个人，或者说的话那一句里已经有了，就是重复，不再单独成句。"""
    by_start = sorted((t for t in turns if t.text), key=lambda t: t.start)
    for i, a in enumerate(by_start):
        for b in by_start[i + 1:]:
            if b.start >= a.end:
                break
            short, long = sorted((a, b), key=lambda t: t.sec)
            if min(a.end, b.end) - b.start < 0.6 * short.sec or not long.text:
                continue
            if short.speaker_id == long.speaker_id or norm_text(short.text) in norm_text(long.text):
                short.text = ""


def _settle_short_turns(turns: list[_Turn]) -> None:
    """「嗯」「对」这类短句没有可靠声纹：跟随同一窗里同一编号的人；没有时跟随 2.5 秒内最近的一句。"""
    votes: dict[tuple[str, int, int], Counter[tuple[str, str]]] = {}
    for t in turns:
        if t.speaker_id:
            votes.setdefault((t.file_id, t.window, t.local_speaker), Counter())[t.speaker_id, t.label] += t.sec
    for i, t in enumerate(turns):
        if t.speaker_id:
            continue
        own = votes.get((t.file_id, t.window, t.local_speaker))
        if own:
            t.assign(*own.most_common(1)[0][0], 0.0)
            continue
        near = [
            (max(t.start - n.end, n.start - t.end), n)
            for n in (turns[j] for j in (i - 1, i + 1) if 0 <= j < len(turns))
            if n.file_id == t.file_id and n.speaker_id
        ]
        gap, neighbour = min(near, key=lambda pair: pair[0], default=(9.9, t))
        t.assign(*((neighbour.speaker_id, neighbour.label) if gap <= 2.5 else (AMBIENT_ID, AMBIENT_LABEL)), 0.0)
