#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 标准库 unittest/mock；被测模块 voicelog/asr，识别库 mlx_whisper 用假模块代替
[OUTPUT]: 可执行测试套件——覆盖识别长度的上限、没听清的不采用、念提示词的识破与复核
[POS]: tests/ 的识别入口测试；实时与离线都从 asr.transcribe 过，这里出错两边都会丢句子
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "voicelog"))

import asr  # noqa: E402

PROMPT = "以下是简体中文普通话的日常口语记录。其中可能夹杂English。 可能出现的词：展厅、言壤、Obsidian。"


class TestWhisper(unittest.TestCase):
    def setUp(self):
        self.whisper = mock.Mock()
        patches = (mock.patch.dict(sys.modules, mlx_whisper=self.whisper),
                   mock.patch.object(asr.transcribe_sensevoice, "sensevoice_ready", return_value=False))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def hear(self, *answers: str | list[tuple[str, float]], sec: float = 1.0, prompt: str | None = PROMPT) -> str:
        """识别库依次给出 answers，返回 asr 最终采用的那句。一遍可以分几段，各有各的把握。"""
        self.whisper.transcribe.reset_mock()
        self.whisper.transcribe.side_effect = [
            {"segments": [{"text": t, "avg_logprob": sure} for t, sure in ([(a, -0.3)] if isinstance(a, str) else a)]}
            for a in answers]
        text = asr.transcribe(np.zeros(int(sec * asr.SR), np.float32), "/模型", "zh", prompt)
        self.assertEqual(self.whisper.transcribe.call_count, len(answers), "识别的遍数")
        return text

    def test_the_prompt_read_back_is_not_what_was_said(self):
        for echo in ("词：展厅、言壤、Obsidian。", "这些词：展厅。", "可能出现的词", "以下是简体中文普通话的日常口语记录。"):
            with self.subTest(echo=echo):
                self.assertEqual(self.hear(echo, " 您 "), "您")
                self.assertIsNone(self.whisper.transcribe.call_args.kwargs["initial_prompt"])
        self.assertEqual(self.hear("可能出现的词", ""), "")

    def test_words_from_the_prompt_can_really_be_said(self):
        self.assertEqual(self.hear("言壤、Obsidian", "眼让 Obsidian"), "言壤、Obsidian")
        self.assertEqual(self.hear("展厅。", "展厅"), "展厅。")

    def test_what_could_not_be_made_out_is_not_written(self):
        self.assertEqual(self.hear([("中斜", -3.1)]), "")
        self.assertEqual(self.hear("这些词：展厅。", [("dije dije", -3.1)]), "")
        self.assertEqual(self.hear([("我们先把这些训练的计划", -0.96)]), "我们先把这些训练的计划", "吵，但听得出是真话")
        self.assertEqual(self.hear([(" 前半句，", -0.4), ("再加UN", -4.6), ("后半句。", -0.5)]), "前半句，后半句。")

    def test_ordinary_speech_is_heard_once(self):
        for said in ("把展厅放在一楼，靠近入口的位置", "词", "好的。", ""):
            with self.subTest(said=said):
                self.assertEqual(self.hear(said), said)
        self.assertEqual(self.hear("可能出现的词", prompt=None), "可能出现的词")

    def test_a_scrap_of_sound_cannot_hold_the_recogniser_for_long(self):
        limits = {}
        for sec in (0.25, 1.0, 5.0, 12.0, 60.0):
            self.hear("好", sec=sec)
            limits[sec] = self.whisper.transcribe.call_args.kwargs["sample_len"]
        self.assertLessEqual(limits[0.25], 30)
        self.assertGreaterEqual(limits[1.0], 40)            # 一秒里说得再快也够用
        self.assertGreaterEqual(limits[5.0], 100)
        self.assertEqual((limits[12.0], limits[60.0]), (224, 224), "长句沿用 Whisper 自己的上限")


if __name__ == "__main__":
    unittest.main()
