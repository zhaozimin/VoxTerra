#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 标准库 unittest/tempfile；依赖 tests/fake_audio 的假麦克风；依赖 voicelog/engine 的 Engine
[OUTPUT]: 对外提供 ROOT、wait_until、TempDirCase、RecorderCase
[POS]: test_engine 与 test_shells 共用的场景：一个临时数据目录，一台接着假麦克风、假识别模型的引擎
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "voicelog"), str(ROOT / "tests")]

import asr  # noqa: E402
import microphone  # noqa: E402
import recorder as recorder_module  # noqa: E402
from engine import Engine  # noqa: E402
from fake_audio import FakeMic, LoudIsVoice, listen  # noqa: E402


def wait_until(condition, sec=30.0):
    """等一件事发生，发生了立刻返回真。上限放宽，机器忙时不误报。"""
    end = time.monotonic() + sec
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return False


class TempDirCase(unittest.TestCase):
    """每个用例一个临时数据目录，环境变量也指过去，绝不碰本机真实数据。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        env = mock.patch.dict(os.environ, {
            "VOICELOG_DATA_DIR": str(self.dir),
            "HOME": str(self.dir),
            "VOICELOG_DISABLE_AUTO_CHECK": "1",
        })
        env.start()
        self.addCleanup(env.stop)


class RecorderCase(TempDirCase):
    CONFIG = ""

    def setUp(self):
        super().setUp()
        self.vault = self.dir / "日志"
        (self.dir / "config.yaml").write_text(
            f'vault_path: "{self.vault}"\nfallback_path: "{self.dir / "备用"}"\ntimezone: "Asia/Shanghai"\n'
            f'asr_model: "{self.dir / "models" / "whisper-mlx-tiny"}"\n{self.CONFIG}', encoding="utf-8")
        weights = self.dir / "models" / "whisper-mlx-tiny" / "weights.npz"
        weights.parent.mkdir(parents=True)
        weights.write_bytes(b"0" * (2 << 20))
        self.asr = mock.Mock(side_effect=listen)
        for p in (mock.patch.object(recorder_module, "load_silero_vad", LoudIsVoice),
                  mock.patch.object(recorder_module, "Microphone", FakeMic),
                  mock.patch.object(asr, "transcribe", self.asr),
                  mock.patch.object(microphone, "ask_permission", lambda: None),
                  mock.patch.object(microphone, "permission_denied", lambda: False)):
            p.start()
            self.addCleanup(p.stop)
        FakeMic.current, FakeMic.opened = None, 0

    def start(self) -> Engine:
        eng = Engine(self.dir, self.dir)
        eng.recorder.start()
        self.addCleanup(eng.recorder.close, 5)
        self.assertTrue(wait_until(lambda: FakeMic.current))
        return eng

    def lines(self, day="2026-05-20", base=None):
        note = (base or self.vault) / f"{day}.md"
        return [ln for ln in note.read_text(encoding="utf-8").splitlines() if ln.startswith("- ")] if note.exists() else []

    def wait_lines(self, *expected, **where):
        wait_until(lambda: len(self.lines(**where)) >= len(expected))
        self.assertEqual(self.lines(**where), list(expected))
