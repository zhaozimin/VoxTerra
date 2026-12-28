#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 sherpa_onnx(Pyannote 3.0 分割 + CAM++ 声纹)、silero_vad、torch，都在用到时才加载；依赖同包 models / audio_io / voiceprint_db
[OUTPUT]: 对外提供 SherpaDiarizer、speech_regions / voice_windows
[POS]: voicelog/diarize 的三个听觉模型的封装：哪里有人声、一段话里谁在什么时候说、这个声音像谁。
       离线管线用全部三个；注册声纹(实时引擎与 batch_worker)只用 voice_windows。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np

from .audio_io import SR
from .models import ensure_diarize_models
from .voiceprint_db import normalize_embedding

_VAD: list[Any] = []                # 只加载一次的 Silero 模型


class SherpaDiarizer:
    """Pyannote 3.0 说话人切分与 CAM++ 512 维声纹。模型在第一次使用时加载。"""

    def __init__(self, models_dir: Path | str | None = None, num_threads: int = 4):
        paths = ensure_diarize_models(models_dir)
        self.seg_path = str(paths["segmentation"])
        self.emb_path = str(paths["embedding"])
        self.num_threads = int(num_threads)
        self._sd = None
        self._extractor = None

    def _embedding_config(self) -> Any:
        import sherpa_onnx as so

        return so.SpeakerEmbeddingExtractorConfig(model=self.emb_path, num_threads=self.num_threads, provider="cpu")

    def segment_window(self, wav_16k: np.ndarray) -> list[dict[str, Any]]:
        """一段紧凑音频 → [{start, end, local_speaker}]，编号只在这一段内有效。"""
        if wav_16k.size < int(0.3 * SR):
            return []
        if self._sd is None:
            import sherpa_onnx as so

            self._sd = so.OfflineSpeakerDiarization(
                so.OfflineSpeakerDiarizationConfig(
                    segmentation=so.OfflineSpeakerSegmentationModelConfig(
                        pyannote=so.OfflineSpeakerSegmentationPyannoteModelConfig(model=self.seg_path),
                        num_threads=self.num_threads,
                        provider="cpu",
                    ),
                    embedding=self._embedding_config(),
                    # 这里的聚类只用来合并同一窗内的人；全天是谁由 voiceprint_db 统一判断
                    clustering=so.FastClusteringConfig(num_clusters=-1, threshold=0.5),
                    min_duration_on=0.3,
                    min_duration_off=0.4,
                )
            )
        result = self._sd.process(np.ascontiguousarray(wav_16k, dtype=np.float32))
        return [
            {"start": float(s.start), "end": float(s.end), "local_speaker": int(s.speaker)}
            for s in result.sort_by_start_time()
            if float(s.end) - float(s.start) >= 0.25
        ]

    def extract_embedding(self, wav_16k: np.ndarray) -> np.ndarray:
        """一段语音 → 归一化的 512 维声纹；太短提取不出时返回空向量。"""
        if self._extractor is None:
            import sherpa_onnx as so

            self._extractor = so.SpeakerEmbeddingExtractor(self._embedding_config())
        stream = self._extractor.create_stream()
        stream.accept_waveform(SR, np.ascontiguousarray(wav_16k, dtype=np.float32).tolist())
        stream.input_finished()
        if not self._extractor.is_ready(stream):
            return np.zeros(0, dtype=np.float32)
        return normalize_embedding(np.asarray(self._extractor.compute(stream), dtype=np.float32))


def speech_regions(wav: np.ndarray, threshold: float, min_speech_ms: int, min_silence_ms: int) -> list[tuple[int, int]]:
    """有人声的区间(采样序号)。"""
    import torch
    from silero_vad import get_speech_timestamps, load_silero_vad

    if not _VAD:
        _VAD.append(load_silero_vad())
    found = get_speech_timestamps(
        torch.from_numpy(np.ascontiguousarray(wav, dtype=np.float32)),
        _VAD[0],
        sampling_rate=SR,
        threshold=threshold,
        min_speech_duration_ms=min_speech_ms,
        min_silence_duration_ms=min_silence_ms,
        speech_pad_ms=150,
    )
    return [(int(t["start"]), int(t["end"])) for t in found]


def voice_windows(wav: np.ndarray, diarizer: SherpaDiarizer, win_sec: float = 4.0) -> list[np.ndarray]:
    """注册声纹用：把一段朗读切成 4 秒一窗、相邻重叠一半，各取一份声纹；不足 2 秒的尾巴不要。"""
    least, win, step = 2 * SR, int(win_sec * SR), int(win_sec * SR / 2)
    chunks = [wav[i:i + win] for i in range(0, max(0, wav.size - least) + 1, step)]
    voices = [diarizer.extract_embedding(c) for c in chunks if c.size >= least]
    return [v for v in voices if v.size]
