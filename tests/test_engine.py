#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 标准库 unittest、numpy、silero_vad 的 VADIterator；依赖 tests/engine_case 与 fake_audio 的场景；
         被测模块 voicelog 的 capture / microphone / recorder / settings / model_center / bridge / engine 与 day_note.LiveNotebook
[OUTPUT]: 可执行测试套件——覆盖切句不丢不重、暂停与掉线、换麦、识别出错、掉盘补写、设置热更新、模型下载、命令与状态
[POS]: tests/ 的实时引擎行为锚点测试；不开真麦克风，不加载识别与声纹模型，数据全在临时目录
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import json
import re
import sys
import threading
import time
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest import mock

import numpy as np
from silero_vad import VADIterator

sys.path.insert(0, str(Path(__file__).resolve().parent))
from contract_case import gaps, sample  # noqa: E402
from engine_case import RecorderCase, TempDirCase, wait_until  # noqa: E402  先导入它：它负责把 voicelog 加进搜索路径

import asr  # noqa: E402
import engine as engine_module  # noqa: E402
import microphone  # noqa: E402
import model_center  # noqa: E402
import model_fetch  # noqa: E402
from bridge import Bridge  # noqa: E402
from capture import BLOCK, SentenceCutter  # noqa: E402
from day_note import LiveNotebook  # noqa: E402
from engine import DayTally  # noqa: E402
from fake_audio import SR, STEP, T0, FakeMic, LoudIsVoice, hush, listen, say  # noqa: E402
from settings import Params, Settings, format_keywords, parse_keywords  # noqa: E402


# ============================================================================
#  切句
# ============================================================================
class TestSentenceCutter(unittest.TestCase):
    def cutter(self, max_sec=30.0):
        return SentenceCutter(VADIterator(LoudIsVoice(), threshold=0.6, sampling_rate=SR,
                                          min_silence_duration_ms=700, speech_pad_ms=100), max_sec)

    def play(self, cutter, when, *sounds):
        out = []
        for block in np.concatenate(sounds).reshape(-1, BLOCK):
            when += STEP
            out += cutter.push(when, block)
        return out, when

    def test_time_is_when_the_speaker_started(self):
        out, _ = self.play(self.cutter(), T0, hush(5), say(1, 2), hush(2))
        self.assertEqual(len(out), 1)
        self.assertAlmostEqual(out[0].start, T0 + 5, delta=0.3)
        self.assertGreater(out[0].wav.size, 2 * SR, "前后各带一点静音，不吃字")

    def test_length_of_speech_leaves_out_the_silence_around_it(self):
        out, _ = self.play(self.cutter(), T0, hush(2), say(1, 0.8), hush(2))
        self.assertAlmostEqual(out[0].speech_sec, 0.8 + 0.2, delta=0.07)      # 检测器自己前后各放宽 0.1 秒

    def test_long_monologue_loses_and_repeats_nothing(self):
        # 40 秒不停顿，只在 12 秒处有 0.4 秒的换气；上限 15 秒
        speech = np.concatenate([say(1, 12), hush(0.4), say(2, 28)])
        speech += np.linspace(0, 1e-4, speech.size, dtype=np.float32)          # 每个采样都不同，才查得出重复
        out, _ = self.play(self.cutter(15), T0, hush(1), speech, hush(2))
        joined = np.concatenate([s.wav for s in out])
        at = np.flatnonzero(joined == speech[0])[0]
        np.testing.assert_array_equal(joined[at:at + speech.size], speech)
        self.assertAlmostEqual(out[0].wav.size / SR, 12.4, delta=0.4, msg="在换气处切开，不切在字中间")
        for a, b in zip(out, out[1:]):
            self.assertAlmostEqual(a.start + a.wav.size / SR, b.start, places=6)

    def test_a_gap_in_the_sound_ends_the_sentence(self):
        c = self.cutter()
        out, when = self.play(c, T0, hush(1), say(1, 2))
        self.assertEqual(out, [])
        out, _ = self.play(c, when + 60, say(2, 2), hush(2))                   # 中间暂停了一分钟
        self.assertEqual([listen(s.wav) for s in out], ["第1句话。", "第2句话。"])
        self.assertAlmostEqual(out[1].start, when + 60, delta=0.3)

    def test_flush_hands_over_a_half_sentence_once(self):
        c = self.cutter()
        self.play(c, T0, hush(1), say(1, 1))
        self.assertTrue(c.speaking)
        self.assertEqual(len(c.flush()), 1)
        self.assertEqual(c.flush(), [])


# ============================================================================
#  麦克风：断没断、要不要换
# ============================================================================
class FakeStream:
    def __init__(self, **kw):
        self.kw = kw

    def start(self): ...
    def stop(self): ...
    def close(self): ...


class TestMicrophone(unittest.TestCase):
    BUILT_IN, USB, AIRPODS = 81, 92, 77

    def setUp(self):
        self.default, self.devices, self.names = self.BUILT_IN, {self.BUILT_IN}, ["MacBook Pro Microphone"]
        self.calls = []
        patches = [
            mock.patch.object(microphone, "default_input", lambda: self.default),
            mock.patch.object(microphone, "all_devices", lambda: frozenset(self.devices)),
            mock.patch.object(microphone, "is_bluetooth", lambda d: d == self.AIRPODS),
            mock.patch.object(microphone.sd, "_terminate", lambda: self.calls.append("terminate")),
            mock.patch.object(microphone.sd, "_initialize", lambda: self.calls.append("initialize")),
            mock.patch.object(microphone.sd, "InputStream", FakeStream),
            mock.patch.object(microphone.sd, "query_devices",
                              lambda: [{"name": n, "max_input_channels": 1} for n in self.names]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def open(self, wanted=None):
        mic = microphone.Microphone(wanted, lambda when, block: None, stall_sec=5)
        mic.__enter__()
        return mic

    def test_device_table_is_read_afresh_at_every_open(self):
        self.open()
        self.assertEqual(self.calls, ["terminate", "initialize"])

    def test_follows_a_new_default_microphone(self):
        mic = self.open()
        mic.check()
        self.default = self.USB
        with self.assertRaises(microphone.MicLost):
            mic.check()

    def test_does_not_follow_bluetooth_headphones(self):
        mic = self.open()
        self.default = self.AIRPODS
        mic.check()
        self.default = self.BUILT_IN                    # 摘下耳机，默认又回到正在用的这支
        mic.check()

    def test_waits_for_the_microphone_named_in_the_config(self):
        mic = self.open("Wireless Mic Rx")
        self.assertEqual(mic.missing, "Wireless Mic Rx")
        self.assertIsNone(mic._stream.kw["device"], "没插着时先用系统默认的")
        mic.check()
        self.devices, self.names = {self.BUILT_IN, self.USB}, [*self.names, "Wireless Mic Rx"]
        with self.assertRaises(microphone.MicLost):
            mic.check()
        again = self.open("wireless mic")
        self.assertEqual((again.missing, again._stream.kw["device"]), ("", 1))
        self.default = self.AIRPODS
        again.check()                                   # 指定了麦克风，系统默认换成什么都不管

    def test_notices_when_the_sound_stops_coming(self):
        mic = self.open()
        mic.heard_at -= 6
        with self.assertRaises(microphone.MicLost):
            mic.check()

    def test_only_real_sound_counts_as_delivering(self):
        mic = self.open()
        self.assertFalse(mic.delivering)
        before = mic.sound_at
        mic._callback(np.zeros((BLOCK, 1), np.float32), BLOCK, None, None)
        self.assertTrue(mic.delivering)
        self.assertEqual(mic.sound_at, before, "全是纯零：麦克风端静音了")


# ============================================================================
#  录音线程
# ============================================================================
class TestRecorder(RecorderCase):
    def test_sentences_are_dated_by_when_they_were_spoken(self):
        def slow(*a):
            time.sleep(0.3)
            return listen(*a)

        self.asr.side_effect = slow
        self.start()
        now = FakeMic.current.feed(T0, hush(1), say(1, 2), hush(60))
        FakeMic.current.feed(now, say(2, 2), hush(1))
        self.wait_lines("- **10:00** 第1句话。", "- **10:01** 第2句话。")

    def test_a_sentence_across_midnight_belongs_to_the_day_it_began(self):
        self.start()
        FakeMic.current.feed(T0 + 14 * 3600 - 2, say(1, 4), hush(1))
        self.wait_lines("- **23:59** 第1句话。")

    def test_pausing_mid_sentence_keeps_what_was_said(self):
        eng = self.start()
        now = FakeMic.current.feed(T0, hush(1), say(1, 2))
        eng.execute("pause", {})
        FakeMic.current.feed(now, say(2, 3))                    # 暂停期间说的不记
        self.wait_lines("- **10:00** 第1句话。")
        eng.execute("resume", {})
        FakeMic.current.feed(now + 600, say(3, 2), hush(1))
        self.wait_lines("- **10:00** 第1句话。", "- **10:10** 第3句话。")

    def test_losing_the_microphone_keeps_the_half_sentence_and_reopens(self):
        eng = self.start()
        FakeMic.current.feed(T0, hush(1), say(1, 2))
        FakeMic.current.trouble = microphone.MicLost("拔掉了")
        self.wait_lines("- **10:00** 第1句话。")
        self.assertTrue(wait_until(lambda: FakeMic.opened == 2 and FakeMic.current))
        self.assertFalse(eng.recorder.live, "重新打开后还没收到声音，不能说在听")
        FakeMic.current.feed(T0 + 30, say(2, 2), hush(1))
        self.assertTrue(eng.recorder.live)
        self.wait_lines("- **10:00** 第1句话。", "- **10:00** 第2句话。")

    def test_one_failed_recognition_is_retried(self):
        eng = self.start()
        self.asr.side_effect = [RuntimeError("显存不足"), "第1句话。"]
        FakeMic.current.feed(T0, say(1, 2), hush(1))
        self.wait_lines("- **10:00** 第1句话。")
        self.assertEqual(eng.issue(), ("", ""))

    def test_a_sentence_that_cannot_be_recognised_does_not_stop_the_next(self):
        eng = self.start()
        self.asr.side_effect = [RuntimeError("坏了"), RuntimeError("坏了"), "后一句。"]
        now = FakeMic.current.feed(T0, say(1, 2), hush(1))
        self.assertTrue(wait_until(lambda: eng.issue()[0] == "asr_failed"))
        FakeMic.current.feed(now, say(2, 2), hush(1))
        self.wait_lines("- **10:00** 后一句。")
        self.assertEqual(eng.issue()[0], "")

    def test_leaving_closes_the_microphone_first_and_writes_everything_heard(self):
        eng = self.start()
        mic_open_while_recognising = []

        def slow(wav, *a):
            time.sleep(0.2)
            mic_open_while_recognising.append(FakeMic.current is not None)
            return listen(wav)

        self.asr.side_effect = slow
        now = T0
        for i in range(1, 6):
            now = FakeMic.current.feed(now, say(i, 1), hush(1))
        FakeMic.current.feed(now, say(6, 1))                    # 退出时正说到一半
        self.assertTrue(eng.recorder.close(10))
        self.assertEqual(self.lines(), [f"- **10:00** 第{i}句话。" for i in range(1, 7)])
        self.assertFalse(any(mic_open_while_recognising[2:]))

    def test_missing_model_is_reported_and_harmless(self):
        eng = self.start()
        eng.settings.change(asr_model=str(self.dir / "models" / "whisper-mlx-base"))
        FakeMic.current.feed(T0, say(1, 2), hush(1))
        self.assertTrue(wait_until(lambda: eng.recorder.backlog_sec == 0))
        self.assertEqual(eng.issue()[0], "model_missing")
        self.asr.assert_not_called()

    def test_vad_settings_apply_without_reopening_the_microphone(self):
        eng = self.start()
        eng.execute("set_params", {"min_silence_ms": 1500.0, "min_speech_ms": 300.0})
        self.assertEqual(eng.settings.cfg["min_silence_ms"], 1500)
        self.assertIsInstance(eng.settings.cfg["min_silence_ms"], int)
        time.sleep(1.2)
        FakeMic.current.feed(T0, say(1, 1), hush(1.2), say(2, 1), hush(2))
        self.wait_lines("- **10:00** 第1句话。第2句话。")
        self.assertEqual(FakeMic.opened, 1)

    def test_choosing_another_microphone_reopens(self):
        eng = self.start()
        eng.settings.change(input_device="Wireless Mic Rx")
        eng.recorder.retune()
        self.assertTrue(wait_until(lambda: FakeMic.opened == 2 and FakeMic.current))
        self.assertEqual(FakeMic.current.wanted, "Wireless Mic Rx")


class TestGates(RecorderCase):
    CONFIG = "speaker_gate: true\n"

    def setUp(self):
        super().setUp()
        self.eng = self.start()
        gate = self.eng.recorder.speaker
        gate.ref = np.ones(192)
        self.verify = mock.patch.object(gate, "verify", return_value=(False, 0.1)).start()
        self.addCleanup(mock.patch.stopall)

    def tally(self):
        self.eng._tally.read("2026-05-20")
        return self.eng._tally.read("2026-05-20")

    def test_clicks_and_far_sounds_are_dropped_before_recognition(self):
        self.eng.settings.change(min_rms_dbfs=-20.0)
        now = FakeMic.current.feed(T0, say(1, 0.032), hush(1))                  # 一声响
        FakeMic.current.feed(now, say(1, 1) * 0.55, hush(1))                    # 太轻：-31 dB
        self.assertTrue(wait_until(lambda: self.tally() == (0, 2)), self.tally())
        self.asr.assert_not_called()

    def test_short_phrases_skip_the_voiceprint(self):
        FakeMic.current.feed(T0, say(1, 0.9), hush(1))                          # 「早上好」约 0.9 秒
        self.wait_lines("- **10:00** 第1句话。")
        self.verify.assert_not_called()

    def test_other_voices_are_dropped(self):
        FakeMic.current.feed(T0, say(1, 3), hush(1))
        self.assertTrue(wait_until(lambda: self.tally() == (0, 1)))
        self.verify.assert_called_once()
        self.assertEqual(self.eng.state["last_score"], 0.1)


class TestEnroll(RecorderCase):
    CONFIG = "enroll_voiced_sec: 10\nenroll_max_sec: 3\n"

    def setUp(self):
        super().setUp()
        self.eng = self.start()
        gate = self.eng.recorder.speaker

        def enroll(wav):
            self.enrolled_sec = wav.size / SR
            gate.ref, gate.last_quality = np.ones(192), 0.9
            return True

        gate.enroll = mock.Mock(side_effect=enroll)

    def test_only_reading_counts_and_nothing_goes_into_the_note(self):
        now = FakeMic.current.feed(T0, say(1, 2))                               # 正说着话就点了注册
        self.eng.recorder.enroll()
        FakeMic.current.feed(now, hush(3), say(2, 11))
        self.assertTrue(wait_until(lambda: not self.eng.state["enrolling"]))
        self.assertEqual((self.eng.state["enroll_result"], self.eng.state["enrolled"]), ("ok", True))
        self.assertAlmostEqual(self.enrolled_sec, 11, delta=0.1)
        FakeMic.current.feed(T0 + 60, say(3, 1), hush(1))
        self.wait_lines("- **10:00** 第1句话。", "- **10:01** 第3句话。")

    def test_the_log_resumes_while_the_voiceprint_is_being_computed(self):
        computing = threading.Event()
        self.eng.recorder.speaker.enroll = mock.Mock(side_effect=lambda wav: computing.wait(10))
        self.addCleanup(computing.set)
        self.eng.recorder.enroll()
        FakeMic.current.feed(T0, say(1, 11))
        self.assertTrue(wait_until(lambda: self.eng.recorder.speaker.enroll.called))
        FakeMic.current.feed(T0 + 60, say(2, 1), hush(1))
        self.wait_lines("- **10:01** 第2句话。")

    def test_too_little_reading_is_refused(self):
        self.eng.recorder.enroll()
        FakeMic.current.feed(T0, say(1, 2))
        self.assertTrue(wait_until(lambda: self.eng.state["enroll_result"] == "fail"))
        self.assertIn("朗读", self.eng.state["enroll_error"])
        self.eng.recorder.speaker.enroll.assert_not_called()

    def test_cancel_then_restart_is_a_fresh_round(self):
        self.eng.recorder.enroll()
        FakeMic.current.feed(T0, say(1, 9))
        self.eng.recorder.cancel_enroll()
        self.assertEqual((self.eng.state["enrolling"], self.eng.state["enroll_result"]), (False, "cancelled"))
        self.eng.recorder.enroll()
        FakeMic.current.feed(T0, say(2, 10.5))
        self.assertTrue(wait_until(lambda: self.eng.state["enroll_result"] == "ok"))
        self.assertAlmostEqual(self.enrolled_sec, 10.5, delta=0.1, msg="上一轮的声音不能混进来")

    def test_an_error_never_leaves_the_window_hanging(self):
        self.eng.recorder.speaker.enroll = mock.Mock(side_effect=MemoryError)
        self.eng.recorder.enroll()
        FakeMic.current.feed(T0, say(1, 11))
        self.assertTrue(wait_until(lambda: self.eng.state["enroll_result"] == "fail"))
        self.assertFalse(self.eng.state["enrolling"])


# ============================================================================
#  笔记：掉盘与补写
# ============================================================================
class TestLiveNotebook(TempDirCase):
    def setUp(self):
        super().setUp()
        self.vault, self.fallback = self.dir / "外置盘", self.dir / "备用"
        self.broken: set[Path] = set()
        real = __import__("day_note").append_line

        def append(base, *a):
            if base in self.broken:
                raise OSError("写不进")
            real(base, *a)

        for p in (mock.patch("day_note.append_line", append),
                  mock.patch("day_note.volume_ready", lambda p: Path(p) not in self.broken)):
            p.start()
            self.addCleanup(p.stop)
        self.book = LiveNotebook(lambda: (self.vault, self.fallback))
        self.settings = Settings(self.dir / "config.yaml")
        self.settings.change(timezone="Asia/Shanghai")

    def write(self, minute, text):
        return self.book.write(self.settings.at(T0 + 60 * minute), text)

    def texts(self):
        note = self.vault / "2026-05-20.md"
        return re.findall(r"^- \*\*\d\d:\d\d\*\* (.+)$", note.read_text(encoding="utf-8"), re.M)

    def test_disk_away_then_back(self):
        self.assertEqual(self.write(0, "一"), "vault")
        self.broken = {self.vault}
        self.assertEqual(self.write(1, "二"), "fallback")
        self.assertEqual(self.book.settle(), "fallback")
        self.broken = set()
        self.assertEqual(self.write(2, "三"), "vault")
        self.assertEqual(self.book.settle(), "vault")
        self.assertEqual(self.texts(), ["一", "二", "三"])
        self.assertEqual(list(self.fallback.glob("*.md")), [])

    def test_nowhere_to_write_keeps_the_words_in_memory_and_in_order(self):
        self.broken = {self.vault, self.fallback}
        self.assertEqual([self.write(0, "一"), self.write(1, "二"), self.book.settle()], ["memory"] * 3)
        self.broken = set()
        self.assertEqual(self.write(2, "三"), "vault")
        self.assertEqual(self.texts(), ["一", "二", "三"])


# ============================================================================
#  设置
# ============================================================================
class TestSettings(TempDirCase):
    def setUp(self):
        super().setUp()
        self.path = self.dir / "config.yaml"
        self.path.write_text('vault_path: "/a"   # 说明\nmin_speech_ms: 400\nreplace:\n  "克劳德": "Claude"\n', encoding="utf-8")
        self.s = Settings(self.path)

    def edit(self, text):
        self.path.write_text(text, encoding="utf-8")

    def test_change_takes_effect_and_is_saved(self):
        self.s.change(ui_language="en", min_speech_ms=500)
        self.assertEqual((self.s.ui_language, self.s.params.min_speech_ms), ("en", 500))
        again = Settings(self.path)
        self.assertEqual((again.ui_language, again.params.min_speech_ms, str(again.vault)), ("en", 500, "/a"))
        self.assertIn("# 说明", self.path.read_text(encoding="utf-8"))
        self.assertFalse(self.s.refresh(), "自己写的不算别人改过")

    def test_hand_edits_are_read_in_once_the_file_settles(self):
        self.edit('vault_path: "/a"\nreplace:\n  "克劳德": "Claude"\n  "欧布西蒂安": "Obsidian"\n')
        self.assertFalse(self.s.refresh(), "刚看到变化，可能还没写完")
        self.assertTrue(self.s.refresh())
        self.assertEqual(self.s.rules["欧布西蒂安"], "Obsidian")

    def test_a_broken_or_missing_file_changes_nothing(self):
        def break_it():
            self.path.with_name("config.yaml.last-good").unlink()       # 连上次可用的一份也没有
            self.edit("vault_path: [\n")

        for damage in (break_it, self.path.unlink):
            damage()
            self.assertFalse(self.s.refresh() or self.s.refresh())
            self.assertEqual(str(self.s.vault), "/a")

    def test_unsaveable_change_still_works_and_says_so(self):
        self.edit("vault_path: [\n")
        self.s.change(primary_language="ja")
        self.assertEqual(self.s.primary_language, "ja")
        self.assertIn("没能存进", self.s.problem)

    def test_vault_on_a_missing_disk_is_refused(self):
        self.assertFalse(self.s.set_vault("/Volumes/没有这块盘/日志"))
        self.assertEqual(str(self.s.vault), "/a")
        self.assertTrue(self.s.set_vault(str(self.dir / "新位置")))
        self.assertTrue((self.dir / "新位置").is_dir())

    def test_nonsense_values_fall_back_to_defaults(self):
        self.edit('timezone: "火星"\nvad_threshold: 很高\nterms: Obsidian\nreplace: [1]\n')
        s = Settings(self.path)
        self.assertEqual((s.timezone, s.params.vad_threshold, s.terms, s.rules), ("", 0.6, ["Obsidian"], {}))

    def test_keywords_round_trip(self):
        rules, terms = parse_keywords("克劳德 = Claude\n# 注释\n\nObsidian\n言让＝言壤\nObsidian\n = 空\n")
        self.assertEqual((rules, terms), ({"克劳德": "Claude", "言让": "言壤"}, ["Obsidian"]))
        self.assertEqual(parse_keywords(format_keywords(rules, terms)), (rules, terms))


# ============================================================================
#  模型
# ============================================================================
class TestModelCenter(TempDirCase):
    def setUp(self):
        super().setUp()
        self.state = {}
        self.settings = Settings(self.dir / "config.yaml")
        self.center = model_center.ModelCenter(self.dir / "models", self.settings, self.state)
        self.release = threading.Event()

    def install(self, url, folder, progress, should_cancel):
        progress(0.5)
        self.release.wait(5)
        if should_cancel():
            return False
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "weights.npz").write_bytes(b"0" * (2 << 20))
        return True

    def test_first_download_is_used_right_away(self):
        self.assertTrue(asr.model_missing(self.center.current))
        with mock.patch.object(model_center, "download_model", self.install):
            self.center.download("small")
            self.assertTrue(wait_until(lambda: self.state["model_pct"] == 50))
            self.release.set()
            self.assertTrue(wait_until(lambda: self.state["model_result"] == "ok"))
        self.assertTrue(self.center.current.endswith("whisper-mlx-small"))
        self.center.delete("small")
        self.assertTrue(Path(self.center.current).is_dir(), "正在用的不能删")

    def test_a_cancelled_download_cannot_disturb_the_next(self):
        with mock.patch.object(model_center, "download_model", self.install):
            self.center.download("small")
            self.center.cancel()
            self.assertEqual((self.state["model_dl"], self.state["model_result"]), (False, "cancelled"))
            self.center.download("tiny")
            self.release.set()
            self.assertTrue(wait_until(lambda: self.state["model_result"] == "ok"))
        self.assertEqual(self.state["model_result_id"], "tiny")
        self.assertFalse((self.dir / "models" / "whisper-mlx-small").exists())

    def test_bytes_read_after_a_cancel_are_not_written(self):
        part = self.dir / "m.part"
        cancelled = []

        class Response:
            headers, status = {"Content-Length": "30"}, 200
            chunks = [b"a" * 10, b"b" * 10, b"c" * 10]

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, _n):
                if len(self.chunks) == 2:                       # 读第二块时用户点了取消又重新下载
                    cancelled.append(True)
                    part_now.append(part.read_bytes())
                return self.chunks.pop(0) if self.chunks else b""

        part_now = []
        with mock.patch.object(model_fetch.urllib.request, "urlopen", lambda *a, **k: Response()):
            self.assertEqual(model_fetch.fetch_all("http://x", part, None, lambda: bool(cancelled)), "cancelled")
        self.assertEqual(part_now, [b"a" * 10], "已下的部分立刻落盘，新的下载才能从正确的位置接上")
        self.assertEqual(part.read_bytes(), b"a" * 10)


# ============================================================================
#  状态与命令
# ============================================================================
class TestDayTally(unittest.TestCase):
    def test_continues_after_a_restart_and_resets_at_midnight(self):
        tally = DayTally({"today_key": "2026-05-20", "count": 57, "dropped": 14})
        tally.add("2026-05-20", True)
        self.assertEqual(tally.read("2026-05-20"), (58, 14))
        self.assertEqual(tally.read("2026-05-21"), (0, 0))
        tally.add("2026-05-20", True)                           # 午夜前说的，午夜后才识别完
        tally.add("2026-05-21", False)
        self.assertEqual(tally.read("2026-05-21"), (0, 1))
        self.assertEqual(DayTally({}).read("2026-05-20"), (0, 0))


class TestBridge(TempDirCase):
    def put(self, name, **order):
        (self.dir / "commands").mkdir(exist_ok=True)
        (self.dir / "commands" / name).write_text(json.dumps(order), encoding="utf-8")

    def test_commands_come_in_order_and_only_once(self):
        b = Bridge(self.dir)
        self.put("0002.json", cmd="resume")
        self.put("0001.json", cmd="pause")
        self.put(".0003.json", cmd="half_written")
        (self.dir / "commands" / "0000.json").write_text("{坏的", encoding="utf-8")
        self.assertEqual(b.take(), [("pause", {}), ("resume", {})])
        self.assertEqual(b.take(), [])

    def test_stale_momentary_commands_are_skipped(self):
        b = Bridge(self.dir)
        old = time.time() - 3600
        self.put("1.json", cmd="open_config", ts=old)
        self.put("2.json", cmd="set_timezone", args={"tz": "Asia/Tokyo"}, ts=old)
        self.put("3.json", cmd="open_config", ts=time.time())
        self.assertEqual([c for c, _ in b.take()], ["set_timezone", "open_config"])

    def test_says_how_far_it_has_got(self):
        def stamp(sec):
            return f"{(time.time() + sec) * 1000:.0f}-000001"
        early, soon, broken = stamp(-60), stamp(1), stamp(2)
        self.put(early + ".json", cmd="pause")
        b = Bridge(self.dir)
        b.take()
        self.assertGreater(b.done, early, "启动前就发出的命令，第一次取走后都算执行过")
        self.assertLess(b.done, soon, "还没取走的不能算")
        self.put(soon + ".json", cmd="resume")
        (self.dir / "commands" / (broken + ".json")).write_text("{坏的", encoding="utf-8")
        b.take()
        self.assertEqual(b.done, broken, "读不懂的也要算过去，否则界面永远等不到")

    def test_unreadable_state_counts_as_none(self):
        b = Bridge(self.dir)
        b.state_path.write_text("[1", encoding="utf-8")
        self.assertEqual(b.last_state(), {})


class TestEngine(RecorderCase):
    def test_commands_change_settings_for_good(self):
        eng = self.start()
        eng.execute("set_timezone", {"tz": "Asia/Tokyo"})
        eng.execute("save_keywords", {"text": "克劳德 = Claude\nObsidian"})
        eng.execute("set_language", {"primary": "en"})
        eng.execute("speaker_gate", {"on": True})
        eng.execute("没有这条", {})
        eng.execute("set_vault", {"wrong": 1})
        s = Settings(self.dir / "config.yaml")
        self.assertEqual((s.timezone, s.rules, s.terms, s.primary_language, s.speaker_gate),
                         ("Asia/Tokyo", {"克劳德": "Claude"}, ["Obsidian"], "en", True))
        self.assertTrue(eng.recorder.speaker_on)

    def test_new_keywords_apply_to_the_next_sentence(self):
        eng = self.start()
        now = FakeMic.current.feed(T0, say(1, 1), hush(1))
        self.wait_lines("- **10:00** 第1句话。")
        eng.execute("save_keywords", {"text": "句话 = 条"})
        FakeMic.current.feed(now, say(2, 1), hush(1))
        self.wait_lines("- **10:00** 第1句话。", "- **10:00** 第2条。")

    def test_state_says_where_the_words_go(self):
        eng = self.start()
        eng.execute("set_vault", {"path": "/Volumes/没有这块盘/日志"})
        self.assertEqual(eng.issue(), ("vault_rejected", "/Volumes/没有这块盘/日志"))
        eng.settings.change(vault_path="/Volumes/没有这块盘/日志")
        FakeMic.current.feed(T0, say(1, 1), hush(1))
        self.wait_lines("- **10:00** 第1句话。", base=self.dir / "备用")
        self.assertEqual(eng.issue()[0], "on_fallback")
        eng.publish()
        state = json.loads((self.dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual((state["sink"], state["issue"]["code"]), ("fallback", "on_fallback"))
        self.assertTrue(state["today_file"].startswith(str(self.dir / "备用")), "界面显示的是正在写的那一份")

    def test_a_voiceprint_recorded_elsewhere_takes_effect_at_once(self):
        # 在应用里录「我的声音」时，写声纹文件的是离线进程
        eng = engine_module.Engine(self.dir, self.dir)
        eng.refresh()
        self.assertFalse(eng.state["enrolled"])
        gate, voice = eng.recorder.speaker, np.eye(192)[0]
        gate.profile_path.parent.mkdir(parents=True, exist_ok=True)
        np.save(gate.profile_path, voice)
        eng.refresh()
        self.assertTrue(eng.state["enrolled"])
        np.testing.assert_array_equal(gate.ref, voice)
        gate.profile_path.unlink()
        eng.refresh()
        self.assertFalse(eng.state["enrolled"])

    def test_a_gate_that_lets_everyone_in_is_reported(self):
        eng = self.start()
        eng.execute("speaker_gate", {"on": True})
        gate = eng.recorder.speaker
        gate.ref = np.eye(192)[0]
        with mock.patch.object(gate, "available", return_value=True), \
                mock.patch.object(gate, "_model", side_effect=OSError("连不上")):
            FakeMic.current.feed(T0, say(1, 2), hush(1))
            self.wait_lines("- **10:00** 第1句话。")
        self.assertEqual(eng.issue(), ("gate_down", "OSError: 连不上"))

    def test_update_check_tells_failure_from_up_to_date(self):
        eng = self.start()
        for found, failed, latest in ((None, True, None), ("0.1", False, None), ("99.0", False, "99.0")):
            with mock.patch.object(engine_module.release_policy, "fetch_manifest", return_value=(None, "offline")), \
                    mock.patch.object(engine_module.update_check, "latest_version", return_value=found):
                eng.execute("check_update", {})
                self.assertTrue(wait_until(lambda: not eng.state["update_checking"]))
            self.assertEqual((eng.state["update_failed"], eng.state["update_latest"]), (failed, latest))


# ============================================================================
#  与 SwiftUI 界面的约定：tests/contract 里的样例两边共用，mac/Tests 用同一份检验界面那一侧
# ============================================================================
class TestContract(RecorderCase):
    def test_published_state_has_the_agreed_fields(self):
        eng = self.start()
        eng.state.update(model_dl_id="small", model_result="fail", model_result_id="base", update_latest="2.2")
        eng.refresh()
        with mock.patch.object(model_center.ModelCenter, "downloaded", ["turbo"]):
            eng.publish()
        published = json.loads((self.dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(gaps(published, sample("state.json")), [])
        self.assertEqual(gaps(sample("state.json"), published), [], "引擎写了约定里没有的字段")

    def test_every_agreed_command_works_and_no_other_exists(self):
        eng = self.start()
        orders = sample("commands.json")
        self.assertEqual({o["cmd"] for o in orders}, {n[4:] for n in dir(eng) if n.startswith("_do_")})
        with mock.patch.object(engine_module.log, "error") as unknown, \
                mock.patch.object(engine_module.log, "exception") as failed, \
                mock.patch.object(engine_module.subprocess, "run") as opened, \
                mock.patch.object(engine_module.release_policy, "fetch_manifest", return_value=(None, "offline")), \
                mock.patch.object(engine_module.update_check, "latest_version", return_value=None), \
                mock.patch.object(model_center, "download_model", return_value=False):
            for o in orders:
                args = {"path": str(self.dir / "新位置")} if o["cmd"] == "set_vault" else o["args"]
                eng.execute(o["cmd"], args)
            self.assertTrue(wait_until(lambda: eng.state["update_checked"]))
        self.assertEqual((unknown.call_args_list, failed.call_args_list), ([], []))
        self.assertEqual(opened.call_args[0][0][:2], ["open", "-t"])
        s = eng.settings
        self.assertEqual((s.timezone, s.primary_language, s.secondary_language), ("Asia/Tokyo", "ja", ""))
        self.assertEqual((s.params.vad_threshold, s.params.min_speech_ms), (0.65, 250))

    def test_parameter_defaults_are_the_agreed_ones(self):
        self.assertEqual(asdict(Params()), sample("params.json"))


if __name__ == "__main__":
    unittest.main()
