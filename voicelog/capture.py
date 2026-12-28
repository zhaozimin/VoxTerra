#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 numpy；依赖 diarize.audio_io 的 SR / quietest_moment；人声检测器由调用方传入(silero 的 VADIterator)
[OUTPUT]: 对外提供 BLOCK、Sentence、SentenceCutter
[POS]: 实时引擎的切句器：带时刻的声音块进，带开口时刻的整句出。不碰麦克风，不碰识别，只被 recorder.py 调用。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

import numpy as np

from diarize.audio_io import SR, quietest_moment

BLOCK = 512                 # Silero 在 16kHz 下要求每块正好 512 个采样(32 毫秒)
_LEAD_BLOCKS = 8            # 听到人声时往前多带约 0.25 秒，免得吃掉第一个字
_GAP_SEC = 1.0              # 相邻两块的时刻差出这么多，说明中间没在听
_CUT_TAIL_SEC = 10          # 一口气说得太长时，在末尾这么长的一段里找最安静的地方切


@dataclass(frozen=True)
class Sentence:
    start: float            # 开口的时刻(epoch 秒)
    wav: np.ndarray         # 含首尾静音的整段波形
    speech_sec: float       # 其中从第一声到最后一声的长度，不含首尾静音


class SentenceCutter:
    """一句话在停顿处结束。说得太久就在最安静处切开，后半段算下一句，一个采样也不丢、不重。
    声音流中断(暂停、注册声纹、麦克风掉线、电脑休眠)时，已经说出口的半句照样交出去。"""

    def __init__(self, vad: Callable[..., dict[str, int] | None], max_sec: float):
        self._vad: Any = vad
        self._max = int(max_sec * SR)
        self._lead: deque[tuple[float, np.ndarray]] = deque(maxlen=_LEAD_BLOCKS)
        self._parts: list[np.ndarray] = []
        self._size = 0
        self._start = 0.0           # 正在听的这句从什么时刻开始
        self._voice_from = 0        # 这句第一声的位置，用检测器自己的采样计数
        self._last: float | None = None

    @property
    def speaking(self) -> bool:
        return bool(self._parts)

    def push(self, when: float, block: np.ndarray) -> list[Sentence]:
        """收下一块声音，返回因此说完的句子。when 是这一块最后一个采样的时刻。"""
        broken = self._last is not None and abs(when - self._last) > _GAP_SEC
        done = self.flush() if broken else []
        self._last = when
        self._lead.append((when, block))
        event = self._vad(block, return_seconds=False) or {}
        if self._parts:
            self._add(block)
        elif "start" in event:
            first_when, first = self._lead[0]
            self._start, self._voice_from = first_when - first.size / SR, event["start"]
            for _, b in self._lead:
                self._add(b)
        if self._parts and "end" in event:
            done.append(self._take(self._size, (event["end"] - self._voice_from) / SR))
        elif self._size > self._max:
            tail = min(self._size // 2, _CUT_TAIL_SEC * SR)
            cut = self._size - tail + quietest_moment(np.concatenate(self._parts)[-tail:])
            done.append(self._take(cut, cut / SR))
            self._voice_from += cut
        return done

    def flush(self) -> list[Sentence]:
        """不会再有后续声音了：把没说完的半句交出去，检测器从头开始。"""
        done = [self._take(self._size, self._size / SR)] if self._parts else []
        self._lead.clear()
        self._last = None
        self._vad.reset_states()
        return done

    def _add(self, block: np.ndarray) -> None:
        self._parts.append(block)
        self._size += block.size

    def _take(self, size: int, speech_sec: float) -> Sentence:
        wav = np.concatenate(self._parts)
        sentence = Sentence(self._start, wav[:size], speech_sec)
        rest = wav[size:]
        self._parts, self._size = ([rest], rest.size) if rest.size else ([], 0)
        self._start += size / SR
        return sentence
