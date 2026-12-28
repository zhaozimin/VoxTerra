#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 numpy；依赖 transcribe_sensevoice(SenseVoice ONNX) 与 mlx_whisper(Whisper MLX，用到时才加载)；
         依赖 model_fetch 的 model_ready、i18n 的识别提示词
[OUTPUT]: 对外提供 MANAGED、model_dir / resolve_model / bundled_models / model_missing / build_prompt / transcribe
[POS]: voicelog 的语音识别唯一入口，实时引擎与离线管线共用。配置里的模型写法(auto、本地目录、仓库名)在这里
       解析成实际位置，提示词在这里拼好，再看模型目录决定用哪种引擎。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Sequence

import numpy as np

import i18n
import transcribe_sensevoice
from model_fetch import model_ready

MANAGED = "auto"                    # 配置写 auto：由言壤自己下载和存放模型


def model_dir(models_root: Path | str, model_id: str) -> Path:
    """某一档模型在托管目录里的位置。"""
    name = transcribe_sensevoice.SENSEVOICE_DIR_NAME if model_id == "sensevoice" else f"whisper-mlx-{model_id}"
    return Path(models_root) / name


def resolve_model(cfg: dict[str, Any], models_root: Path | str, bundled_root: Path | str | None = None) -> str:
    """配置 → 实际使用的模型位置。auto 先用安装包内置的，没有就指向托管目录(可能尚未下载)。"""
    chosen = str(cfg.get("asr_model") or cfg.get("model") or MANAGED).strip()
    if chosen.lower() != MANAGED:
        return os.path.expanduser(chosen)
    bundled = model_dir(bundled_root, "turbo") if bundled_root else None
    return str(bundled if bundled and model_ready(bundled) else model_dir(models_root, "turbo"))


def bundled_models() -> Path:
    """安装包里自带模型的目录(离线版安装包才有内容)。"""
    return Path(getattr(sys, "_MEIPASS", "") or Path(__file__).resolve().parent) / "models"


def model_missing(model: str) -> bool:
    """本地目录里没有完整的模型。仓库名交给识别库自己去取，不算缺失。"""
    return os.path.isabs(model) and not model_ready(model)


def build_prompt(custom: str | None, terms: Sequence[str]) -> str:
    """Whisper 的提示词：基础句 + 夹杂的外语 + 词库，让它更可能一次就听对常用词。"""
    base = i18n.prompt(custom or "")
    return (base + i18n.t("prompt_terms", terms="、".join(terms))).strip() if terms else base


def transcribe(wav: np.ndarray, model: str, language: str | None = None, prompt: str | None = None) -> str:
    """一段 16kHz 单声道语音 → 文字。SenseVoice 不接受提示词，Whisper 用提示词偏向常用术语。"""
    audio = np.ascontiguousarray(wav, dtype=np.float32)
    if transcribe_sensevoice.sensevoice_ready(model):
        result = transcribe_sensevoice.transcribe(audio, path_or_hf_repo=model, language=language or "auto")
    else:
        import mlx_whisper

        result = mlx_whisper.transcribe(
            audio,
            path_or_hf_repo=model,
            language=language or None,
            initial_prompt=prompt or None,
            condition_on_previous_text=False,       # 不带入上一句，免得一处复读滚成一片
        )
    return (result.get("text") or "").strip()
