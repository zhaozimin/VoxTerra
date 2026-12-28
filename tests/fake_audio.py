#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 numpy；依赖 voicelog/capture 的 BLOCK
[OUTPUT]: 对外提供 T0、LoudIsVoice、FakeMic、say / hush / listen
[POS]: 实时引擎测试共用的假听觉：响的块算人声，声音的大小就是它的「内容」。全程不碰真麦克风，不加载模型。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import datetime as dt
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "voicelog"))
from capture import BLOCK          # noqa: E402

SR = 16000
STEP = BLOCK / SR
T0 = dt.datetime(2026, 5, 20, 10, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


class LoudIsVoice:
    """顶替 silero 模型：VADIterator 仍是真的，只是把「响」当成人声。"""

    def reset_states(self) -> None:
        pass

    def __call__(self, block, rate):
        return type("P", (), {"item": staticmethod(lambda: float(np.abs(np.asarray(block)).mean() > 0.02))})


def say(number: int, sec: float) -> np.ndarray:
    """第 number 句话：声音大小编码了是第几句，listen 能认出来。"""
    n = round(sec / STEP) * BLOCK
    return np.where(np.arange(n) % 2, 1.0, -1.0).astype(np.float32) * (0.05 * number)


def hush(sec: float) -> np.ndarray:
    return np.full(round(sec / STEP) * BLOCK, 0.0005, np.float32)


def listen(wav: np.ndarray, *_args) -> str:
    """顶替识别模型：按先后写出听到了哪几句。"""
    heard: list[int] = []
    for block in wav[: wav.size // BLOCK * BLOCK].reshape(-1, BLOCK):
        number = round(float(np.abs(block).mean()) / 0.05)
        if number and (not heard or heard[-1] != number):
            heard.append(number)
    return "".join(f"第{n}句话。" for n in heard)


class FakeMic:
    """顶替 Microphone。feed 把一段声音按时刻喂给引擎；trouble 设成异常，下次 check 就抛出。"""
    current: FakeMic | None = None
    opened = 0

    def __init__(self, wanted, on_block, stall_sec=5.0):
        self.wanted, self._on_block = wanted, on_block
        self.missing, self.delivering, self.trouble = "", False, None

    def __enter__(self) -> FakeMic:
        self.heard_at = self.sound_at = time.monotonic()
        FakeMic.opened += 1
        FakeMic.current = self
        return self

    def __exit__(self, *_exc) -> None:
        self.delivering = False
        FakeMic.current = None

    def check(self) -> None:
        if self.trouble:
            raise self.trouble

    def feed(self, when: float, *sounds: np.ndarray) -> float:
        """从 when 这个时刻起依次播放，返回播完的时刻。"""
        for block in np.concatenate(sounds).reshape(-1, BLOCK):
            when += STEP
            self.heard_at, self.delivering = time.monotonic(), True
            self._on_block(when, block.copy())
        return when
