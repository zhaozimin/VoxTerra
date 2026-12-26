#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 tarfile/shutil/tempfile/pathlib；复用上级 model_fetch 的断点续传下载器(_fetch_to_part)
[OUTPUT]: 对外提供 DIARIZE_MODELS 常量、resolve_diarize_model_paths / diarize_models_ready / ensure_diarize_models
[POS]: voicelog/diarize 的离线模型获取中枢，负责下载与校验 Apache-2.0 的 Pyannote 3.0 分割与达摩院 CAM++ 中文声纹 ONNX 模型
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import os
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Callable

# 复用 voicelog/model_fetch.py 的成熟断点续传原语，避免重复造轮子
_VOICELOG_DIR = str(Path(__file__).resolve().parent.parent)
if _VOICELOG_DIR not in sys.path:
    sys.path.insert(0, _VOICELOG_DIR)

import model_fetch  # noqa: E402

PYANNOTE_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    "speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2"
)
CAMPPLUS_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    "speaker-recongition-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"
)

PYANNOTE_REL = Path("sherpa-onnx-pyannote-segmentation-3-0/model.int8.onnx")
PYANNOTE_ALT_REL = Path("sherpa-onnx-pyannote-segmentation-3-0/model.onnx")
CAMPPLUS_REL = Path("3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx")

_MIN_PYANNOTE_BYTES = 1_000_000   # int8 ~1.5MB / fp32 ~5.9MB
_MIN_CAMPPLUS_BYTES = 10_000_000  # ~28MB


def default_diarize_models_dir() -> Path:
    """默认存放于 VoiceLog 托管模型目录下的 diarize/ 子目录。"""
    env_dir = os.environ.get("VOICELOG_DATA_DIR", "").strip()
    base = Path(os.path.expanduser(env_dir)) if env_dir else (
        Path.home() / "Library/Application Support/VoiceLog"
    )
    return base / "models" / "diarize"


def resolve_diarize_model_paths(models_dir: Path | str | None = None) -> dict[str, Path]:
    """返回 Pyannote 分割与 CAM++ 声纹模型的期望本地路径(优先 int8，回退 fp32)。"""
    root = Path(models_dir) if models_dir else default_diarize_models_dir()
    seg_int8 = root / PYANNOTE_REL
    seg_fp32 = root / PYANNOTE_ALT_REL
    seg = seg_int8 if seg_int8.is_file() else (seg_fp32 if seg_fp32.is_file() else seg_int8)
    return {
        "root": root,
        "segmentation": seg,
        "embedding": root / CAMPPLUS_REL,
    }


def diarize_models_ready(models_dir: Path | str | None = None) -> bool:
    """两个 ONNX 模型均存在且达到最小体积门槛才算就绪。"""
    paths = resolve_diarize_model_paths(models_dir)
    seg, emb = paths["segmentation"], paths["embedding"]
    if not seg.is_file() or seg.stat().st_size < _MIN_PYANNOTE_BYTES:
        return False
    if not emb.is_file() or emb.stat().st_size < _MIN_CAMPPLUS_BYTES:
        return False
    return True


def _resumable_download_file(
    url: str,
    dest: Path,
    min_bytes: int,
    progress_cb: Callable[[float], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> bool:
    """复用 model_fetch._fetch_to_part 将单个文件断点续传到 dest(同盘 .part 原子替换)。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.parent / f".{dest.name}.part"
    stalls = 0
    total_dl = 0
    known_total = 0

    while True:
        if should_cancel and should_cancel():
            return False
        info: dict = {}
        try:
            eof = model_fetch._fetch_to_part(url, part, progress_cb, should_cancel, info)
        except model_fetch._Cancelled:
            return False
        except Exception:
            eof = False

        nread = int(info.get("nread", 0))
        total_dl += nread
        if info.get("total"):
            known_total = int(info["total"])

        have = part.stat().st_size if part.exists() else 0
        if eof and not info.get("partial"):
            if have >= min_bytes and (not known_total or have >= known_total):
                os.replace(part, dest)
                if progress_cb:
                    progress_cb(1.0)
                return True
            if known_total and have < known_total:
                eof = False

        cap = int(known_total * model_fetch._WASTE_FACTOR) if known_total else model_fetch._ABS_CAP
        if total_dl > cap:
            return False

        if nread > 0:
            stalls = 0
            nap = model_fetch._MIN_NAP
        else:
            stalls += 1
            if stalls >= model_fetch._MAX_STALLS:
                return False
            nap = min(2.0 * stalls, model_fetch._BACKOFF_MAX)

        if model_fetch._nap(nap, should_cancel):
            return False


def _safe_extract_tar_bz2(archive: Path, dest_dir: Path) -> None:
    """防止路径穿越的安全 tar.bz2 解压(先解至同盘临时目录再原子搬入)。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".diarize_extract_", dir=dest_dir))
    try:
        with tarfile.open(archive, "r:bz2") as tf:
            for member in tf.getmembers():
                target = (tmp / member.name).resolve()
                if not str(target).startswith(str(tmp.resolve())):
                    raise ValueError(f"Unsafe tar member path: {member.name}")
            tf.extractall(tmp)
        for item in tmp.iterdir():
            dst = dest_dir / item.name
            if dst.exists():
                if dst.is_dir():
                    shutil.rmtree(dst)
                else:
                    dst.unlink()
            shutil.move(str(item), str(dst))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def ensure_diarize_models(
    models_dir: Path | str | None = None,
    progress_cb: Callable[[str, float], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Path]:
    """确保 Pyannote 3.0 与 CAM++ 两个 ONNX 模型已就绪；缺失时断点续传拉取。"""
    paths = resolve_diarize_model_paths(models_dir)
    root = paths["root"]
    root.mkdir(parents=True, exist_ok=True)

    seg = paths["segmentation"]
    if not seg.is_file() or seg.stat().st_size < _MIN_PYANNOTE_BYTES:
        archive = root / "sherpa-onnx-pyannote-segmentation-3-0.tar.bz2"
        ok = _resumable_download_file(
            PYANNOTE_URL,
            archive,
            min_bytes=_MIN_PYANNOTE_BYTES,
            progress_cb=(lambda p: progress_cb("pyannote", p)) if progress_cb else None,
            should_cancel=should_cancel,
        )
        if not ok:
            raise RuntimeError("Pyannote 3.0 分割模型下载失败，请检查网络后重试")
        _safe_extract_tar_bz2(archive, root)
        archive.unlink(missing_ok=True)

    emb = paths["embedding"]
    if not emb.is_file() or emb.stat().st_size < _MIN_CAMPPLUS_BYTES:
        ok = _resumable_download_file(
            CAMPPLUS_URL,
            emb,
            min_bytes=_MIN_CAMPPLUS_BYTES,
            progress_cb=(lambda p: progress_cb("campplus", p)) if progress_cb else None,
            should_cancel=should_cancel,
        )
        if not ok:
            raise RuntimeError("达摩院 CAM++ 中文声纹模型下载失败，请检查网络后重试")

    final_paths = resolve_diarize_model_paths(root)
    if not diarize_models_ready(root):
        raise RuntimeError("离线声纹模型校验未通过，文件不完整")
    return final_paths
