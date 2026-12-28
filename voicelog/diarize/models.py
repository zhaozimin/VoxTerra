#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 tarfile/shutil/tempfile/pathlib；依赖上级 model_fetch 的断点续传下载、storage 的 data_dir
[OUTPUT]: 对外提供 resolve_diarize_model_paths / diarize_models_ready / ensure_diarize_models / extract_tar_bz2
[POS]: voicelog/diarize 的离线模型获取中枢，负责下载与校验 Apache-2.0 的 Pyannote 3.0 分割与达摩院 CAM++ 中文声纹 ONNX 模型
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import shutil
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Callable

_VOICELOG_DIR = str(Path(__file__).resolve().parent.parent)
if _VOICELOG_DIR not in sys.path:
    sys.path.insert(0, _VOICELOG_DIR)

from model_fetch import download_file  # noqa: E402
from storage import data_dir  # noqa: E402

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
    return data_dir() / "models" / "diarize"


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


def extract_tar_bz2(archive: Path, dest_dir: Path) -> None:
    """解压到同盘临时目录再搬进 dest_dir，最后删掉压缩包。压缩包损坏时也删掉它，下次重新下载。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".extract_", dir=dest_dir))
    try:
        with tarfile.open(archive, "r:bz2") as tf:
            tf.extractall(tmp, filter="data")           # 拒绝绝对路径、越界链接等夹带
        for item in tmp.iterdir():
            dst = dest_dir / item.name
            if dst.is_dir():
                shutil.rmtree(dst)
            item.replace(dst)
        archive.unlink()
    except (tarfile.TarError, EOFError) as e:
        archive.unlink(missing_ok=True)
        raise RuntimeError("下载的模型文件已损坏，请重新下载") from e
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
        report = (lambda p: progress_cb("pyannote", p)) if progress_cb else None
        if not download_file(PYANNOTE_URL, archive, _MIN_PYANNOTE_BYTES, report, should_cancel):
            raise RuntimeError("分声组件没有下载完，请检查网络后重试")
        extract_tar_bz2(archive, root)

    emb = paths["embedding"]
    if not emb.is_file() or emb.stat().st_size < _MIN_CAMPPLUS_BYTES:
        report = (lambda p: progress_cb("campplus", p)) if progress_cb else None
        if not download_file(CAMPPLUS_URL, emb, _MIN_CAMPPLUS_BYTES, report, should_cancel):
            raise RuntimeError("声纹组件没有下载完，请检查网络后重试")

    final_paths = resolve_diarize_model_paths(root)
    if not diarize_models_ready(root):
        raise RuntimeError("分声组件的文件不完整，请重新下载")
    return final_paths
