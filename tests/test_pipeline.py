#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 标准库 unittest/tempfile/contextlib/io/json、numpy、av(现场编码测试音频)；被测模块 voicelog/diarize 的 audio_io / turns / checkpoint /
         pipeline 与 voicelog/batch_worker
[OUTPUT]: 可执行测试套件——覆盖音频读取的时间轴与损坏文件、句段切分、断点续跑、单文件隔离、删除原录音的门禁、离线进程的状态与错误输出
[POS]: tests/ 的离线管线行为锚点测试；用合成音频和假模型，不下载、不加载任何真模型
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import av
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "voicelog"))

import batch_worker  # noqa: E402
from contract_case import gaps, sample  # noqa: E402
from diarize import pipeline as pipeline_module  # noqa: E402
from diarize.audio_io import (  # noqa: E402
    SR,
    AudioUnreadable,
    DecodeReport,
    decode_blocks,
    iter_audio_windows,
    iter_spans,
    write_wav_16k,
)
from diarize.pipeline import BatchPipeline, PipelineConfig, PipelineOutput  # noqa: E402
from diarize.turns import merge_pieces, split_long  # noqa: E402
from diarize.voiceprint_db import VoiceprintDB, normalize_embedding  # noqa: E402

BJ = dt.timezone(dt.timedelta(hours=8))
MY_VOICE = normalize_embedding(np.random.default_rng(3).normal(size=512))


def tone(sec: float) -> np.ndarray:
    return (0.25 * np.sin(2 * np.pi * 440 * np.arange(int(sec * SR)) / SR)).astype(np.float32)


def track(total: float, *speech: tuple[float, float]) -> np.ndarray:
    """total 秒的静音，在给定的 (开始, 结束) 处放上人声(用单音代替)。"""
    wav = np.zeros(int(total * SR), dtype=np.float32)
    for start, end in speech:
        wav[int(start * SR):int(start * SR) + tone(end - start).size] = tone(end - start)
    return wav


def loud_parts(wav: np.ndarray, *_) -> list[tuple[int, int]]:
    """代替人声检测：每 20 毫秒看一眼有没有声音。"""
    hop = SR // 50
    on = [bool(np.abs(wav[i:i + hop]).mean() > 0.01) for i in range(0, wav.size, hop)] + [False]
    edges = [i for i in range(len(on)) if on[i] != (on[i - 1] if i else False)]
    return [(a * hop, b * hop) for a, b in zip(edges[::2], edges[1::2])]


def encode(path: Path, wav: np.ndarray, codec: str) -> None:
    with av.open(str(path), "w") as out:
        stream = out.add_stream(codec, rate=SR, layout="mono")
        frame = av.AudioFrame.from_ndarray((wav * 32767).astype(np.int16)[None], format="s16", layout="mono")
        frame.sample_rate = SR
        for chunk in (frame, None):
            out.mux(stream.encode(chunk))


class OneVoice:
    """假的分声模型：整段都是同一个人。"""

    def segment_window(self, wav):
        return [{"start": 0.0, "end": wav.size / SR, "local_speaker": 0}]

    def extract_embedding(self, wav):
        return MY_VOICE


class TempCase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)

    def record(self, name: str, wav: np.ndarray) -> Path:
        write_wav_16k(self.root / name, wav)
        return self.root / name


class TestAudioReading(TempCase):
    def test_windows_join_without_gap_or_overlap_and_cut_in_silence(self):
        wav = track(65, (3, 18.5), (19.4, 33), (35, 58))
        path = self.record("a.wav", wav)
        windows = list(iter_audio_windows(path, window_sec=20))
        whole = np.concatenate([w for _, _, w in windows])
        self.assertTrue(np.allclose(whole, wav, atol=1e-3))
        self.assertTrue(all(w.size <= 20 * SR for _, _, w in windows))
        self.assertTrue(18.5 <= windows[1][1] <= 19.4)              # 切在两句之间的停顿里

    def test_spans_are_cut_from_the_same_timeline(self):
        wav = np.arange(30 * SR, dtype=np.float32) / (30 * SR) * 0.9
        path = self.record("a.wav", wav)
        spans = [(0.5, 2.0), (1.0, 12.5), (11.0, 11.5), (29.0, 31.0)]
        got = list(iter_spans(path, spans))
        for (start, end), piece in zip(spans, got):
            self.assertTrue(np.allclose(piece, wav[int(start * SR):int(end * SR)], atol=1e-3))

    def test_incomplete_file_is_reported(self):
        path = self.root / "a.mp3"
        encode(path, track(60, (1, 59)), "mp3")
        report = DecodeReport()
        list(decode_blocks(path, report))
        self.assertEqual(report.problem, "")
        path.write_bytes(path.read_bytes()[: path.stat().st_size // 2])
        report = DecodeReport()
        self.assertGreater(sum(b.size for b in decode_blocks(path, report)), 25 * SR)
        self.assertIn("只解出", report.problem)

    def test_damage_in_the_middle_does_not_shift_what_follows(self):
        path = self.root / "a.flac"
        encode(path, track(60, (10, 11), (50, 51)), "flac")
        data = bytearray(path.read_bytes())
        middle = len(data) // 2
        data[middle:middle + 1500] = np.random.default_rng(1).bytes(1500)
        path.write_bytes(data)
        report = DecodeReport()
        wav = np.concatenate(list(decode_blocks(path, report)))
        self.assertAlmostEqual(loud_parts(wav)[-1][0] / SR, 50.0, delta=0.05)
        self.assertGreaterEqual(report.bad_packets, 1)

    def test_not_audio(self):
        path = self.root / "a.mp3"
        path.write_bytes(b"not audio" * 1000)
        with self.assertRaises(AudioUnreadable):
            list(decode_blocks(path))


class TestTurns(unittest.TestCase):
    def test_merge_joins_only_the_same_person_close_in_time(self):
        pieces = [(0, 2, 0), (2.4, 5, 0), (5.1, 6, 1), (6.2, 8, 0), (20, 45, 0), (45.2, 50, 0)]
        self.assertEqual(merge_pieces(pieces), [(0, 5, 0), (5.1, 6, 1), (6.2, 8, 0), (20, 45, 0), (45.2, 50, 0)])

    def test_long_speech_is_split_at_its_quietest_moments(self):
        wav = tone(100)
        wav[int(24.8 * SR):int(25.2 * SR)] *= 0.1
        parts = split_long((1000.0, 1100.0, 3), wav, 1000.0)
        self.assertEqual((parts[0][0], parts[-1][1]), (1000.0, 1100.0))
        self.assertTrue(all(a[1] == b[0] for a, b in zip(parts, parts[1:])))
        self.assertTrue(all(end - start <= 28 for start, end, _ in parts))
        self.assertAlmostEqual(parts[0][1], 1025.0, delta=0.2)


class PipelineCase(TempCase):
    def run_files(self, *files: Path, say=lambda wav, cfg: "一句测试", over=None, model="m1", **cfg) -> PipelineOutput:
        db = VoiceprintDB(self.root / "vp.sqlite")
        db.enroll_self([MY_VOICE])
        config = PipelineConfig(whisper_model=model, checkpoint_db=self.root / "ck.sqlite", min_cluster_sec=0.0, **cfg)
        pipeline = BatchPipeline(config, db, diarizer=OneVoice(), vad_fn=loud_parts, asr_fn=say)
        return pipeline.process_files(list(files), time_overrides=over)


class TestPipeline(PipelineCase):
    def test_every_second_of_speech_is_recognised_exactly_once(self):
        path = self.record("REC_20261225_100000.wav", track(70, (5, 45), (46.5, 52), (60, 61)))
        out = self.run_files(path, window_sec=20.0)
        spans = sorted((t.rel_start, t.rel_end) for t in out.turns)
        self.assertAlmostEqual(sum(b - a for a, b in spans), 46.5, delta=0.3)
        self.assertTrue(all(a[1] <= b[0] + 0.02 for a, b in zip(spans, spans[1:])))

    def test_overlapping_voices_do_not_repeat_the_same_words(self):
        path = self.record("REC_20261225_100000.wav", track(12, (1, 9)))
        other = normalize_embedding(np.random.default_rng(4).normal(size=512))
        voices = iter([MY_VOICE, other, MY_VOICE])
        said = iter(["预算控制在二十万以内", "二十万", "嗯", "我不同意"])

        class Overlap(OneVoice):
            def segment_window(self, wav):
                spans = [(0.0, 6.0, 0), (2.0, 3.0, 1), (4.0, 4.6, 0), (5.0, 7.5, 1)]
                return [{"start": a, "end": b, "local_speaker": who} for a, b, who in spans]

            def extract_embedding(self, wav):
                return next(voices)

        with mock.patch(__name__ + ".OneVoice", Overlap):
            out = self.run_files(path, say=lambda wav, cfg: next(said))
        self.assertEqual([t.text for t in out.turns], ["预算控制在二十万以内", "我不同意"])
        self.assertEqual(out.files[0].turn_count, 2)

    def test_no_sentence_is_longer_than_the_recogniser_accepts(self):
        out = self.run_files(self.record("REC_20261225_100000.wav", track(150, (5, 145))))
        self.assertLessEqual(max(t.rel_end - t.rel_start for t in out.turns), 28.0)

    def test_resume_after_interruption_even_if_the_file_was_moved(self):
        path = self.record("REC_20261225_100000.wav", track(40, *((i, i + 1) for i in range(1, 39, 2))))
        heard = []

        def interrupted(wav, cfg):
            heard.append(1)
            if len(heard) == 10:
                raise KeyboardInterrupt
            return "一句测试"

        with self.assertRaises(KeyboardInterrupt):
            self.run_files(path, say=interrupted)
        moved = self.root / "moved" / path.name
        moved.parent.mkdir()
        shutil.move(path, moved)
        again = []
        out = self.run_files(moved, say=lambda wav, cfg: again.append(1) or "一句测试")
        self.assertEqual((len(out.turns), len(again)), (19, 19 - 9))
        self.assertEqual(out.files[0].source_path, str(moved.resolve()))

    def test_given_start_time_applies_on_a_rerun(self):
        path = self.record("REC_20261225_100000.wav", track(6, (1, 4)))
        self.run_files(path)
        want = dt.datetime(2026, 12, 20, 9, 0, tzinfo=BJ).timestamp()
        out = self.run_files(path, over={str(path): want})
        self.assertAlmostEqual(out.turns[0].abs_epoch, want + 1, delta=0.1)
        self.assertEqual(out.files[0].time_resolution.source, "manual")

    def test_another_model_is_never_served_the_old_text(self):
        path = self.record("REC_20261225_100000.wav", track(6, (1, 4)))
        self.run_files(path, say=lambda wav, cfg: "旧模型的结果", model="old")
        out = self.run_files(path, say=lambda wav, cfg: "新模型的结果", model="new")
        self.assertEqual(out.turns[0].text, "新模型的结果")

    def test_one_bad_file_does_not_stop_the_others(self):
        good = self.record("REC_20261225_100000.wav", track(6, (1, 4)))
        bad = self.root / "REC_20261225_110000.mp3"
        bad.write_bytes(b"not audio" * 20_000)
        twin = self.root / "copy.wav"
        shutil.copy(good, twin)
        out = self.run_files(bad, good, twin, self.root / "missing.wav")
        self.assertEqual(len(out.turns), 1)
        broken, fine, repeated, missing = out.files
        self.assertEqual(fine.error, "")
        self.assertIn("文件", broken.error)
        self.assertIn("内容相同", repeated.error)
        self.assertTrue(missing.error)

    def test_a_batch_of_only_bad_files_still_tells_what_is_wrong_with_each(self):
        bad = self.root / "a.mp3"
        bad.write_bytes(b"not audio" * 5_000)
        out = self.run_files(bad, self.root / "missing.wav")
        self.assertEqual(out.turns, [])
        self.assertIn("文件打不开", out.files[0].error)
        self.assertIn("文件读不出来", out.files[1].error)

    def test_a_failing_sentence_is_reported_and_a_broken_recogniser_stops(self):
        path = self.record("REC_20261225_100000.wav", track(40, *((i, i + 1) for i in range(1, 39, 2))))
        calls = []

        def sometimes(wav, cfg):
            calls.append(1)
            if len(calls) == 3:
                raise ValueError("boom")
            return "一句测试"

        with contextlib.redirect_stderr(io.StringIO()):
            out = self.run_files(path, say=sometimes)
            self.assertEqual((len(out.turns), out.files[0].problem), (18, "有 1 句识别出错"))
            with self.assertRaisesRegex(RuntimeError, "语音识别无法工作：model gone"):
                self.run_files(path, say=mock.Mock(side_effect=OSError("model gone")), model="other")

    def test_speech_without_text_is_reported(self):
        path = self.record("REC_20261225_100000.wav", track(200, (1, 80), (90, 180)))
        out = self.run_files(path, say=lambda wav, cfg: "")
        self.assertIn("没能转成文字", out.files[0].problem)

    def test_clips_only_come_from_sentences_with_text(self):
        path = self.record("REC_20261225_100000.wav", track(60, *((i, i + 4) for i in range(2, 58, 8))))
        texts = iter(["", "谢谢观看"] + ["第三句", "第四句", "第五句", "第六句", "第七句"])
        out = self.run_files(path, say=lambda wav, cfg: next(texts), clips_dir=self.root / "clips")
        self.assertEqual(len(out.clips), 3)
        spoken = {t.rel_start for t in out.turns}
        self.assertTrue(all(c.rel_start in spoken and Path(c.clip_path).is_file() for c in out.clips))


class WorkerCase(PipelineCase):
    """用真实命令行入口跑离线进程，只把模型换成假的。"""

    def setUp(self):
        super().setUp()
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.data = self.root / "data"
        VoiceprintDB(self.data / "voiceprints.sqlite").enroll_self([MY_VOICE])
        for patch in (
            mock.patch.dict(os.environ, {"VOICELOG_DATA_DIR": str(self.data)}),
            mock.patch.object(batch_worker, "ensure_diarize_models"),
            mock.patch.object(batch_worker.asr, "model_missing", return_value=False),
            mock.patch.object(pipeline_module, "SherpaDiarizer", lambda *_, **__: OneVoice()),
            mock.patch.object(pipeline_module, "speech_regions", loud_parts),
            mock.patch.object(pipeline_module.asr, "transcribe", lambda *_: "一句测试"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def worker(self, *argv: str) -> tuple[int, dict, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = batch_worker.main(["--vault", str(self.vault), "--timezone", "Asia/Shanghai", *argv])
        return code, json.loads(out.getvalue()) if code == 0 else {}, err.getvalue().strip().split("\n")[-1]

    def state(self) -> dict:
        return json.loads((self.data / "batch_state.json").read_text(encoding="utf-8"))


class TestWorker(WorkerCase):
    def test_only_completely_transcribed_recordings_are_deleted(self):
        good = self.record("REC_20261225_100000.wav", track(8, (1, 4)))
        silent = self.record("REC_20261225_110000.wav", track(9))
        cut = self.root / "REC_20261225_120000.mp3"
        encode(cut, track(60, (1, 59)), "mp3")
        cut.write_bytes(cut.read_bytes()[: cut.stat().st_size // 2])
        junk = self.root / "REC_20261225_130000.mp3"
        junk.write_bytes(b"\0" * 5000)
        with contextlib.redirect_stderr(io.StringIO()):
            code, result, _ = self.worker("run", "--quiet", "--delete-source", *map(str, (good, silent, cut, junk)))
        self.assertEqual(code, 0)
        self.assertEqual(result["deleted_sources"], [str(good.resolve())])
        self.assertEqual([p.exists() for p in (good, silent, cut, junk)], [False, True, True, True])
        reasons = {Path(k["source"]).name: k["reason"] for k in result["kept_sources"]}
        self.assertIn("没有识别出文字", reasons[silent.name])
        self.assertIn("只解出", reasons[cut.name])
        self.assertIn("打不开", reasons[junk.name])
        note = (self.vault / "2026-12-25.md").read_text(encoding="utf-8")
        self.assertIn("- **10:00:01** [我] 一句测试", note)

    def test_recording_stays_when_the_note_cannot_be_read_back(self):
        path = self.record("REC_20261225_100000.wav", track(8, (1, 4)))
        with mock.patch.object(batch_worker, "sentences_on_disk", return_value=0):
            _, result, _ = self.worker("run", "--quiet", "--delete-source", str(path))
        self.assertTrue(path.exists())
        self.assertIn("读回来", result["kept_sources"][0]["reason"])

    def test_output_has_what_the_app_reads(self):
        good = self.record("REC_20261225_100000.wav", track(8, (1, 4)))
        junk = self.root / "REC_20261225_110000.mp3"
        junk.write_bytes(b"\0" * 5000)
        agreed = sample("worker.json")
        _, result, _ = self.worker("run", "--quiet", "--delete-source", str(good), str(junk))
        self.assertEqual(gaps(result, agreed["run"]), [])
        self.assertEqual(gaps(self.state(), agreed["state"]), [])
        _, people, _ = self.worker("speakers")
        self.assertEqual(gaps(people, agreed["speakers"]), [])

    def test_state_file_tells_what_happened(self):
        path = self.record("REC_20261225_100000.wav", track(8, (1, 4)))
        self.worker("run", "--quiet", str(path))
        state = self.state()
        self.assertEqual((state["running"], state["stage"], state["err"]), (False, "done", ""))
        self.assertIn("写入 1 天的笔记，共 1 句", state["detail"])
        self.assertTrue(path.exists())

    def test_one_unreadable_recording_is_kept_with_its_reason(self):
        junk = self.root / "REC_20261225_130000.mp3"
        junk.write_bytes(b"\0" * 5000)
        code, result, _ = self.worker("run", "--quiet", "--delete-source", str(junk))
        self.assertEqual((code, result["detail"]), (0, "录音都没能处理，笔记没有变化"))
        self.assertEqual([k["source"] for k in result["kept_sources"]], [str(junk.resolve())])
        self.assertIn("打不开", result["kept_sources"][0]["reason"])
        self.assertEqual(list(self.vault.glob("*.md")), [])

    def test_failure_ends_with_one_readable_line(self):
        path = self.record("REC_20261225_100000.wav", track(8, (1, 4)))
        with mock.patch.object(batch_worker, "volume_ready", return_value=False):
            code, _, last = self.worker("run", "--quiet", str(path))
        self.assertEqual((code, last), (1, f"[错误] 日志所在的磁盘没有连接：{self.vault}"))
        self.assertEqual((self.state()["running"], self.state()["stage"]), (False, "error"))
        code, _, last = self.worker("hide", "--date", "2026-12-25", "--speaker", "x")
        self.assertEqual((code, last.startswith("[错误] 没有找到 2026-12-25")), (1, True))

    def test_enrolling_says_whether_the_live_gate_learned_the_voice_too(self):
        path = self.record("我.wav", track(20, (1, 18)))
        for error in ("", "连不上"):
            gate = mock.Mock(last_err=error, **{"enroll.return_value": not error})
            with mock.patch("speaker.SpeakerGate", return_value=gate), \
                    mock.patch.object(batch_worker, "SherpaDiarizer"), \
                    mock.patch.object(batch_worker, "speech_regions", loud_parts), \
                    mock.patch.object(batch_worker, "voice_windows", return_value=[MY_VOICE]):
                code, result, _ = self.worker("enroll-self", str(path), "--sync-live")
            self.assertEqual((code, result["ok"], result["live_error"]), (0, True, error))
            self.assertEqual(gaps(result, sample("worker.json")["enroll"]), [])

    def test_settings_and_models_come_from_the_folder_the_engine_uses(self):
        """源码运行时，配置与识别模型在代码旁边而不在数据目录里。两处各放一份配置，读到的必须是前者。"""
        path = self.record("REC_20261225_100000.wav", track(8, (1, 4)))
        app = self.root / "app"
        for folder, language in ((app, "ja"), (self.data, "en")):
            folder.mkdir(exist_ok=True)
            (folder / "config.yaml").write_text(f"primary_language: {language}\n", encoding="utf-8")
        self.addCleanup(batch_worker.i18n.set_primary, "")
        with mock.patch.object(batch_worker, "app_dir", return_value=app), \
                mock.patch.object(batch_worker.asr, "model_missing", return_value=False) as missing, \
                mock.patch.object(pipeline_module.asr, "transcribe", return_value="一句测试") as heard:
            code, _, _ = self.worker("run", "--quiet", str(path))
        self.assertEqual(code, 0)
        missing.assert_called_once_with(str(app / "models" / "whisper-mlx-turbo"))
        self.assertIn("ja", heard.call_args.args[1:])

    def test_nothing_starts_without_the_disk_or_the_model(self):
        path = self.record("REC_20261225_100000.wav", track(8, (1, 4)))
        with mock.patch.object(batch_worker, "volume_ready", return_value=False):
            self.assertIn("磁盘没有连接", self.worker("run", "--quiet", str(path))[2])
        with mock.patch.object(batch_worker.asr, "model_missing", return_value=True):
            self.assertIn("模型还没有下载", self.worker("run", "--quiet", str(path))[2])
        self.assertEqual(list(self.vault.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
