#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 numpy；依赖 transcribe_sensevoice(SenseVoice ONNX) 与 mlx_whisper(Whisper MLX，用到时才加载)；
         依赖 model_fetch 的 model_ready、text_polish 的 norm_text
[OUTPUT]: 对外提供 MANAGED、model_dir / resolve_model / bundled_models / model_missing / transcribe
[POS]: voicelog 的语音识别唯一入口，实时引擎与离线管线共用。配置里的模型写法(auto、本地目录、仓库名)在这里
       解析成实际位置，再看模型目录决定用哪种引擎。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import os
import sys
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import numpy as np

import transcribe_sensevoice
from model_fetch import model_ready
from text_polish import norm_text

MANAGED = "auto"                    # 配置写 auto：由言壤自己下载和存放模型
SR = 16000
_HEARD = -1.0                       # Whisper 自己的及格线：平均对数概率低于它就算没听清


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


def transcribe(wav: np.ndarray, model: str, language: str | None = None, prompt: str | None = None) -> str:
    """一段 16kHz 单声道语音 → 文字。SenseVoice 不接受提示词，Whisper 用提示词偏向常用术语。"""
    audio = np.ascontiguousarray(wav, dtype=np.float32)
    if transcribe_sensevoice.sensevoice_ready(model):
        result = transcribe_sensevoice.transcribe(audio, path_or_hf_repo=model, language=language or "auto")
        return (result.get("text") or "").strip()
    text = _whisper(audio, model, language, prompt)
    if prompt and _recites(text, prompt):               # 不带提示词再听一遍：真说过的话两遍相近，照旧保留
        again = _whisper(audio, model, language, None)
        if SequenceMatcher(None, norm_text(text), norm_text(again), autojunk=False).ratio() < 0.5:
            return again
    return text


def _whisper(audio: np.ndarray, model: str, language: str | None, prompt: str | None) -> str:
    """没及格时 Whisper 会逐级升高温度再试，六次都没及格，写出来的就是随机凑的字，不采用。
    真话即使淹没在噪声里也在线上：实测信噪比低到 2 分贝，最低 -0.96；听不清的残音多在 -1.5 到 -4.6。"""
    import mlx_whisper

    result = mlx_whisper.transcribe(
        audio,
        path_or_hf_repo=model,
        language=language or None,
        initial_prompt=prompt or None,
        condition_on_previous_text=False,               # 不带入上一句，免得一处复读滚成一片
        sample_len=_most_tokens(audio.size / SR),
        logprob_threshold=_HEARD,
    )
    return "".join(s["text"] for s in result["segments"] if s["avg_logprob"] >= _HEARD).strip()


def _most_tokens(sec: float) -> int:
    """这么长的声音最多说得出多少词元(人说话每秒不到 16 个)。遇到听不清的残音，Whisper 会一直复读到上限，
    再换五个温度各来一遍：用它自带的上限 224，半秒的声音要认十几秒，后面的话全都排队。"""
    return min(224, 20 + int(20 * sec))


def _recites(text: str, prompt: str) -> bool:
    """这句话是不是在念提示词。声音听不清时 Whisper 会这样，常常掐头去尾、改一两个字，所以看最长的连续重合是否过半。"""
    said, hint = norm_text(text), norm_text(prompt)
    same = SequenceMatcher(None, said, hint, autojunk=False).find_longest_match().size
    return same >= 2 and same * 2 >= len(said)
