#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 sherpa_onnx.OfflineRecognizer.from_sense_voice、numpy；复用 diarize/models.py 断点续传与安全解压原语
[OUTPUT]: 对外提供 SENSEVOICE_URL / sensevoice_ready / ensure_sensevoice_model / transcribe（与 mlx_whisper.transcribe 同构）
[POS]: voicelog 的达摩院 SenseVoice-Small 本地中文识别封装，被实时引擎(voicelog_menubar.py)与离线引擎(diarize/pipeline.py)共用
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import os
import re
import threading
from pathlib import Path
from typing import Any, Callable

import numpy as np

SENSEVOICE_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
    "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09.tar.bz2"
)
SENSEVOICE_DIR_NAME = "sensevoice-small"
_MIN_ONNX_BYTES = 50_000_000  # int8 ONNX ~228MB

_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], Any] = {}
_TAG_RE = re.compile(r"<\|[^|]+\|>")
_SPACED_ACRONYM_RE = re.compile(r"(?<![A-Za-z])(?:[A-Z]\s+){1,5}[A-Z](?![A-Za-z])")


def default_sensevoice_dir() -> Path:
    env_dir = os.environ.get("VOICELOG_DATA_DIR", "").strip()
    base = Path(os.path.expanduser(env_dir)) if env_dir else (
        Path.home() / "Library/Application Support/VoiceLog"
    )
    return base / "models" / SENSEVOICE_DIR_NAME


def _find_sensevoice_files(model_dir: Path | str) -> tuple[Path | None, Path | None]:
    """在 model_dir 或其直接子目录中找到 (model.int8.onnx / model.onnx, tokens.txt)。"""
    d = Path(model_dir)
    if not d.is_dir():
        return None, None
    search_dirs = [d] + [p for p in sorted(d.iterdir()) if p.is_dir()]
    for cur in search_dirs:
        tokens = cur / "tokens.txt"
        if not tokens.is_file():
            continue
        for name in ("model.int8.onnx", "model.onnx"):
            onnx = cur / name
            if onnx.is_file() and onnx.stat().st_size >= _MIN_ONNX_BYTES:
                return onnx, tokens
    return None, None


def sensevoice_ready(model_dir: Path | str) -> bool:
    """SenseVoice 模型目录同时具备足量 ONNX 权重与 tokens.txt 才算就绪。"""
    onnx, tokens = _find_sensevoice_files(model_dir)
    return onnx is not None and tokens is not None


def ensure_sensevoice_model(
    dest_dir: Path | str | None = None,
    progress_cb: Callable[[float], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> Path:
    """确保 SenseVoice-Small int8 ONNX 模型已就绪；缺失时断点续传下载并原子解压。"""
    from diarize.models import _resumable_download_file, _safe_extract_tar_bz2

    dest = Path(dest_dir) if dest_dir else default_sensevoice_dir()
    if sensevoice_ready(dest):
        if progress_cb:
            progress_cb(1.0)
        return dest

    dest.mkdir(parents=True, exist_ok=True)
    archive = dest.parent / f".{dest.name}.tar.bz2"
    ok = _resumable_download_file(
        SENSEVOICE_URL,
        archive,
        min_bytes=_MIN_ONNX_BYTES,
        progress_cb=progress_cb,
        should_cancel=should_cancel,
    )
    if not ok:
        raise RuntimeError("SenseVoice-Small 模型下载中断或失败，已保留进度，可点击重试续传")
    _safe_extract_tar_bz2(archive, dest)
    archive.unlink(missing_ok=True)

    if not sensevoice_ready(dest):
        raise RuntimeError("SenseVoice-Small 解压后模型校验未通过")
    return dest


def _get_recognizer(model_dir: str, language: str) -> Any:
    # SenseVoice language 支持: "auto" / "zh" / "en" / "ja" / "ko" / "yue"
    lang = language if language in ("zh", "en", "ja", "ko", "yue") else "auto"
    key = (model_dir, lang)
    with _LOCK:
        rec = _CACHE.get(key)
        if rec is not None:
            return rec
        onnx, tokens = _find_sensevoice_files(model_dir)
        if onnx is None or tokens is None:
            raise FileNotFoundError(f"SenseVoice 模型未就绪: {model_dir}")
        import sherpa_onnx as so

        threads = max(2, min(6, os.cpu_count() or 4))
        rec = so.OfflineRecognizer.from_sense_voice(
            model=str(onnx),
            tokens=str(tokens),
            num_threads=threads,
            language=lang,
            use_itn=True,
            provider="cpu",
        )
        _CACHE[key] = rec
        return rec


def transcribe(
    audio: np.ndarray,
    path_or_hf_repo: str | Path = "",
    language: str | None = "zh",
    **_: Any,
) -> dict[str, str]:
    """与 mlx_whisper.transcribe 对齐的转写接口：输入 16kHz float32 单声道，返回 {'text': ...}。"""
    model_dir = str(path_or_hf_repo or default_sensevoice_dir())
    wav = np.ascontiguousarray(audio, dtype=np.float32).reshape(-1)
    if wav.size < 1600:
        return {"text": ""}
    # 中文+中英混说时用 "auto" 或 "zh" 均可，但 "auto" 对中英混说保留英文单词更自然；
    # 若用户明确指定主语言为 zh/en/ja 则透传给 SenseVoice。
    lang = (language or "auto").strip().lower()
    rec = _get_recognizer(model_dir, lang)
    stream = rec.create_stream()
    stream.accept_waveform(16000, wav)
    rec.decode_stream(stream)
    raw = str(getattr(stream.result, "text", "") or "")
    clean = _TAG_RE.sub("", raw).strip()
    # 合并 SenseVoice 拆散的大写缩写（如 "A I" → "AI", "M O C" → "MOC", "E S C" → "ESC"）
    clean = _SPACED_ACRONYM_RE.sub(lambda m: re.sub(r"\s+", "", m.group(0)), clean)
    return {"text": clean}
