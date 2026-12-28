#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 标准库 unittest/tempfile/datetime/json/random/threading、numpy；被测模块 voicelog/diarize 的 writer/note_sync/session_store 与 voicelog/day_note
[OUTPUT]: 可执行测试套件——覆盖合并写回之后人工改动不丢、删除不复活、说话人不混淆、断电可恢复，以及随机操作序列下的守恒检查
[POS]: tests/ 的写回层行为锚点测试；笔记是用户的，任何一次改写都不许弄丢他写的字、他说的话
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import datetime as dt
import json
import os
import random
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "voicelog"))

import day_note  # noqa: E402
from contract_case import gaps, sample  # noqa: E402
from diarize import writer  # noqa: E402
from diarize.align_merge import OfflineTurn  # noqa: E402
from diarize.media_time import TimeResolution  # noqa: E402
from diarize.note_sync import compose, split_note  # noqa: E402
from diarize.pipeline import FilePipelineSummary, PipelineOutput  # noqa: E402
from diarize.session_store import load_session, session_path  # noqa: E402
from diarize.voiceprint_db import VoiceprintDB, normalize_embedding  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")
DAY, NEXT = "2026-12-25", "2026-12-26"


def at(day: int, hour: int, minute: int = 0, second: int = 0) -> float:
    return dt.datetime(2026, 12, day, hour, minute, second, tzinfo=TZ).timestamp()


def voice(seed: int) -> list[float]:
    return normalize_embedding(np.random.default_rng(seed).normal(size=512)).tolist()


def batch(fid: str, start: float, said: list[tuple[float, str, str]], voices: dict[str, int] | None = None,
          clips: dict[str, list[dict]] | None = None) -> PipelineOutput:
    """said = [(相对秒, 说话人 id, 内容)]；voices = {说话人 id: 声音种子}。"""
    names = {"me": "我", "ambient": "环境人声"}
    turns = [
        OfflineTurn(f"{fid}-{i}", fid, rel, rel + 3, start + rel, sid,
                    names.get(sid, sid.replace("cluster:", "说话人 ")), text, is_self=sid == "me")
        for i, (rel, sid, text) in enumerate(said)
    ]
    clusters = {
        t.speaker_id: {"label": t.speaker_label, "centroid": voice(voices[t.speaker_id]) if voices and t.speaker_id in voices else [],
                       "clips": (clips or {}).get(t.speaker_id, [])}
        for t in turns
    }
    summary = FilePipelineSummary(fid, f"/tmp/{fid}.mp3", TimeResolution(start, 600.0, "filename", "high"), 600.0, 60.0, len(turns))
    embeddings = {t.id: clusters[t.speaker_id]["centroid"] for t in turns if clusters[t.speaker_id]["centroid"]}
    return PipelineOutput(turns=turns, files=[summary], clusters=clusters, clips=[], turn_embeddings=embeddings)


class VaultCase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        env = mock.patch.dict(os.environ, {"VOICELOG_DATA_DIR": str(self.root / "data")})
        env.start()
        self.addCleanup(env.stop)
        self.vault = self.root / "vault"
        self.vault.mkdir()

    def note(self, day: str = DAY) -> Path:
        return self.vault / f"{day}.md"

    def text(self, day: str = DAY) -> str:
        return self.note(day).read_text(encoding="utf-8")

    def write(self, body: str, day: str = DAY) -> None:
        self.note(day).write_text(body, encoding="utf-8")

    def edit(self, old: str, new: str, day: str = DAY) -> None:
        text = self.text(day)
        self.assertIn(old, text)
        self.write(text.replace(old, new), day)

    def commit(self, out: PipelineOutput) -> dict:
        return writer.commit_batch_to_vault(out, self.vault, use_live_anchor=False)

    def client(self) -> PipelineOutput:
        return batch("f1", at(25, 10), [(0, "cluster:A", "你好我是客户甲。"), (60, "cluster:A", "这句是隐私请删掉。")], {"cluster:A": 1})


MORNING = f"# {DAY} 语音日志\n\n- **09:00** 早上先看一遍计划。\n"


class TestNoteRoundTrip(unittest.TestCase):
    def test_untouched_note_is_byte_identical(self):
        note = (
            "---\ntags: [日志]\n---\n\n# 我的标题\n前言\n\n"
            "- **09:00** 早。\n    - 批注\n\n## 下午\n\n- **14:00:05** [我] 开会。\n"
            "- **14:01** [老王] 好。\n\n## 总结\n\n今天不错。\n\n- [ ] 待办\n"
        )
        head, rows = split_note(note)
        entries = []
        for i, row in enumerate(rows):
            row.anchor = f"x{i}"
            entries.append({"line": row.line, "turns": [row.anchor], "lives": [], "epoch": float(i)})
        self.assertEqual(compose(DAY, head, rows, entries), note)

    def test_heading_stays_above_the_lines_it_introduces(self):
        head, rows = split_note("- **09:00** 早。\n随手记\n## 下午\n- **14:00** 开会。\n")
        self.assertEqual((head, rows[0].after, rows[1].before), ([], ["随手记"], ["## 下午"]))


class TestContract(VaultCase):
    def test_session_file_has_what_the_app_reads(self):
        clip = {"clip_path": str(self.vault / ".meta/clips/20261225-230000/cluster_A_1.wav"), "file_id": "f1",
                "rel_start": 60.0, "duration": 3.2, "score": 0.9}
        said = [(0, "me", "我先说。"), (60, "cluster:A", "他接着说。"), (120, "contact:ab12", "老王补充。")]
        self.commit(batch("f1", at(25, 10), said, clips={"cluster:A": [clip]}))
        session = json.loads(session_path(self.vault, DAY).read_text(encoding="utf-8"))
        self.assertEqual(gaps(session, sample("session.json")), [])


class TestUserEditsSurvive(VaultCase):
    def test_lines_spoken_after_the_merge_survive_every_operation(self):
        self.write(MORNING)
        self.commit(self.client())
        operations = (
            lambda: writer.hide_speaker_in_session(self.vault, DAY, "cluster:A"),
            lambda: writer.hide_speaker_in_session(self.vault, DAY, "cluster:A", hidden=False),
            lambda: writer.recalibrate_file_time(self.vault, DAY, "f1", at(25, 11)),
            lambda: writer.rename_speaker_in_session(self.vault, DAY, "cluster:A", "甲总"),
            lambda: self.commit(self.client()),
        )
        for i, operate in enumerate(operations):
            day_note.append_line(self.vault, DAY, f"- **19:3{i}** 新说的第{i}句。")
            day_note.append_line(self.vault, DAY, f"- **19:3{i}** 好的。")
            day_note.append_line(self.vault, DAY, f"- **19:3{i}** 好的。")
            operate()
            for k in range(i + 1):
                self.assertEqual(self.text().count(f"新说的第{k}句。"), 1, f"第 {i} 次操作后")
            self.assertEqual(self.text().count("好的。"), 2 * (i + 1))

    def test_handwritten_text_is_kept_next_to_its_line(self):
        self.write("---\nmood: 好\n---\n" + MORNING + "    批注：计划改到明天\n\n## 我的笔记\n\n单价 300。\n\n- [ ] 明天发合同\n")
        self.commit(self.client())
        text = self.text()
        self.assertTrue(text.startswith("---\nmood: 好\n---\n"))
        self.assertIn("[我] 早上先看一遍计划。\n    批注：计划改到明天\n", text)
        self.assertIn("## 我的笔记\n\n单价 300。\n\n- [ ] 明天发合同\n", text)
        writer.hide_speaker_in_session(self.vault, DAY, "cluster:A")
        self.assertIn("单价 300。", self.text())

    def test_notes_under_a_hidden_line_are_kept(self):
        self.write(MORNING)
        self.commit(self.client())
        self.edit("你好我是客户甲。\n", "你好我是客户甲。\n    他就是上次那位\n")
        writer.hide_speaker_in_session(self.vault, DAY, "cluster:A")
        self.assertNotIn("你好我是客户甲", self.text())
        self.assertIn("他就是上次那位", self.text())

    def test_corrected_words_stay_and_deleted_lines_stay_deleted(self):
        self.write(MORNING)
        self.commit(self.client())
        self.edit("客户甲", "客户贾")
        self.write("".join(ln for ln in self.text().splitlines(True) if "隐私" not in ln))
        writer.rename_speaker_in_session(self.vault, DAY, "cluster:A", "贾总")
        writer.recalibrate_file_time(self.vault, DAY, "f1", at(25, 12))
        self.assertIn("- **12:00:00** [贾总] 你好我是客户贾。", self.text())
        self.assertNotIn("隐私", self.text())

    def test_corrected_line_does_not_bring_back_the_live_wording(self):
        self.write(f"# {DAY} 语音日志\n\n- **10:00** 明天去找延绕公司谈合作。\n")
        self.commit(batch("f1", at(25, 10), [(20, "me", "明天去找延绕公司谈合作。")]))
        self.edit("明天去找延绕公司谈合作。", "后天约言壤的人见面。")
        self.commit(batch("f2", at(25, 15), [(0, "cluster:A", "下午好。")], {"cluster:A": 2}))
        self.assertIn("后天约言壤的人见面。", self.text())
        self.assertNotIn("延绕", self.text())

    def test_renaming_one_line_by_hand_moves_only_that_line(self):
        self.commit(self.client())
        self.edit("[说话人 A] 这句是隐私请删掉。", "[老王] 这句是隐私请删掉。")
        writer.rename_speaker_in_session(self.vault, DAY, "cluster:A", "甲总")
        self.assertIn("[甲总] 你好我是客户甲。", self.text())
        self.assertIn("[老王] 这句是隐私请删掉。", self.text())
        # 之后用界面把甲总也叫老王，两人并成一个
        sid = next(s for s, v in load_session(self.vault, DAY)["speakers"].items() if v["label"] == "甲总")
        writer.rename_speaker_in_session(self.vault, DAY, sid, "老王")
        self.assertEqual([v["label"] for v in load_session(self.vault, DAY)["speakers"].values()], ["老王"])

    def test_deleting_every_line_is_respected(self):
        self.commit(self.client())
        self.write(f"# {DAY} 语音日志\n\n只留这句手写。\n")
        self.commit(batch("f2", at(25, 15), [(0, "cluster:A", "下午好。")], {"cluster:A": 2}))
        self.assertNotIn("客户甲", self.text())
        self.assertIn("只留这句手写。", self.text())
        self.assertEqual(len(load_session(self.vault, DAY)["removed"]), 2)

    def test_note_moved_away_is_not_taken_as_deleting_everything(self):
        self.write(MORNING)
        self.commit(self.client())
        self.note().rename(self.root / "拿走了.md")
        day_note.append_line(self.vault, DAY, "- **20:00** 新的一份。")
        writer.rename_speaker_in_session(self.vault, DAY, "cluster:A", "甲总")
        for kept in ("你好我是客户甲。", "早上先看一遍计划。", "新的一份。"):
            self.assertEqual(self.text().count(kept), 1, kept)

    def test_editor_writing_back_an_old_version_does_not_erase_results(self):
        self.write(MORNING)
        old = self.text()
        self.commit(self.client())
        self.write(old + "- **20:00** 编辑器里刚敲的一行。\n")
        writer.hide_speaker_in_session(self.vault, DAY, "cluster:A")
        writer.hide_speaker_in_session(self.vault, DAY, "cluster:A", hidden=False)
        for kept in ("你好我是客户甲。", "这句是隐私请删掉。", "早上先看一遍计划。", "编辑器里刚敲的一行。"):
            self.assertEqual(self.text().count(kept), 1, kept)

    def test_importing_again_keeps_what_the_user_corrected(self):
        self.commit(self.client())
        self.edit("[说话人 A] 你好我是客户甲。", "[老王] 你好我是客户贾。")
        self.commit(self.client())
        self.assertIn("[老王] 你好我是客户贾。", self.text())
        self.assertNotIn("客户甲", self.text())
        self.assertIn("[说话人 A] 这句是隐私请删掉。", self.text())

    def test_large_deletion_is_respected_but_archived(self):
        self.write(MORNING)
        self.commit(batch("f1", at(25, 10), [(i * 5, "cluster:A", f"会议第{i}句话。") for i in range(60)], {"cluster:A": 1}))
        self.write("".join(ln for ln in self.text().splitlines(True) if "会议第" not in ln or "第0句" in ln))
        writer.rename_speaker_in_session(self.vault, DAY, "cluster:A", "甲总")
        self.assertEqual(self.text().count("会议第"), 1)
        self.assertEqual(len(load_session(self.vault, DAY)["removed"]), 59)


class TestSpeakersAcrossRecordings(VaultCase):
    def test_strangers_of_two_batches_are_not_mixed(self):
        self.commit(batch("f1", at(25, 10), [(0, "cluster:A", "上午的客户甲。")], {"cluster:A": 1}))
        self.commit(batch("f2", at(25, 15), [(0, "cluster:A", "下午的客户乙。")], {"cluster:A": 2}))
        self.assertIn("[说话人 A] 上午的客户甲。", self.text())
        self.assertIn("[说话人 B] 下午的客户乙。", self.text())

    def test_same_voice_in_two_batches_is_one_person(self):
        self.commit(batch("f1", at(25, 10), [(0, "cluster:A", "上午好。"), (9, "cluster:B", "我来听课。")], {"cluster:A": 1, "cluster:B": 2}))
        writer.rename_speaker_in_session(self.vault, DAY, "cluster:B", "小李", enroll_to_db=False)
        self.commit(batch("f2", at(25, 15), [(0, "cluster:A", "下午又见。")], {"cluster:A": 2}))
        self.assertIn("[小李] 下午又见。", self.text())

    def test_importing_the_same_recording_again_keeps_it_hidden(self):
        self.write(MORNING)
        self.commit(self.client())
        writer.hide_speaker_in_session(self.vault, DAY, "cluster:A")
        self.commit(self.client())
        self.assertNotIn("客户甲", self.text())

    def test_ambient_voices_are_renamed_but_never_enrolled(self):
        db = VoiceprintDB(self.root / "vp.sqlite")
        self.commit(batch("f1", at(25, 10), [(0, "ambient", "电视里的声音。")], {"ambient": 3}))
        done = writer.rename_speaker_in_session(self.vault, DAY, "ambient", "电视", voiceprint_db=db)
        self.assertEqual(done["enrolled_samples"], 0)
        self.assertEqual(db.list_speakers(), [])
        self.assertIn("[电视] 电视里的声音。", self.text())

    def test_brackets_in_a_name_cannot_break_the_line(self):
        self.commit(self.client())
        writer.rename_speaker_in_session(self.vault, DAY, "cluster:A", " 甲总[客户]\n")
        self.assertIn("[甲总 客户] 你好我是客户甲。", self.text())
        with self.assertRaises(ValueError):
            writer.rename_speaker_in_session(self.vault, DAY, next(iter(load_session(self.vault, DAY)["speakers"])), "[ ]")

    def test_naming_enrolls_the_longest_samples(self):
        db = VoiceprintDB(self.root / "vp.sqlite")
        self.commit(self.client())
        done = writer.rename_speaker_in_session(self.vault, DAY, "cluster:A", "甲总", voiceprint_db=db)
        self.assertEqual(done["enrolled_samples"], 2)
        self.assertTrue(db.identify(np.asarray(voice(1), dtype=np.float32)).matched)


class TestTimeCorrection(VaultCase):
    def test_sentences_past_midnight_move_together(self):
        self.commit(batch("f1", at(25, 23, 59), [(0, "cluster:A", "午夜前。"), (120, "cluster:A", "午夜后。")], {"cluster:A": 1}))
        self.assertIn("午夜后。", self.text(NEXT))
        done = writer.recalibrate_file_time(self.vault, DAY, "f1", at(25, 20))
        self.assertEqual(done["affected_days"], [DAY, NEXT])
        self.assertIn("- **20:00:00** [说话人 A] 午夜前。\n- **20:02:00** [说话人 A] 午夜后。\n", self.text())
        self.assertFalse(self.note(NEXT).exists())

    def test_letters_of_two_days_are_not_mixed_up(self):
        # 25 日已有别人占了「说话人 A」，同一个陌生人在 25 日叫 B、在 26 日叫 A
        self.commit(batch("f0", at(25, 9), [(0, "cluster:A", "别的录音里的人。")], {"cluster:A": 9}))
        self.commit(batch("f1", at(25, 23, 59), [(0, "cluster:A", "午夜前。"), (120, "cluster:A", "午夜后。")], {"cluster:A": 1}))
        self.assertIn("[说话人 B] 午夜前。", self.text())
        self.assertIn("[说话人 A] 午夜后。", self.text(NEXT))
        writer.recalibrate_file_time(self.vault, DAY, "f1", at(25, 20))
        self.assertIn("[说话人 B] 午夜前。", self.text())
        self.assertIn("[说话人 B] 午夜后。", self.text())

    def test_clock_drift_is_kept(self):
        self.commit(batch("f1", at(25, 9), [(0, "cluster:A", "开头。"), (36000, "cluster:A", "十小时后。")], {"cluster:A": 1}))
        path = session_path(self.vault, DAY)
        session = json.loads(path.read_text(encoding="utf-8"))
        session["files"]["f1"]["anchor_calibration"]["drift_rate"] = 0.001
        path.write_text(json.dumps(session, ensure_ascii=False), encoding="utf-8")
        writer.recalibrate_file_time(self.vault, DAY, "f1", at(25, 9))
        self.assertIn("- **19:00:36** [说话人 A] 十小时后。", self.text())

    def test_reimport_with_another_date_leaves_no_second_copy(self):
        self.commit(batch("f1", at(20, 10), [(0, "cluster:A", "时钟错了的录音。")], {"cluster:A": 1}))
        self.commit(batch("f1", at(25, 10), [(0, "cluster:A", "时钟错了的录音。")], {"cluster:A": 1}))
        self.assertFalse(self.note("2026-12-20").exists())
        self.assertEqual(self.text().count("时钟错了的录音。"), 1)


class TestInterruptions(VaultCase):
    def crash_at(self, target: str, nth: int = 1):
        """第 nth 次原子写到名字含 target 的文件时断电。"""
        import storage

        real, seen = storage.atomic_write_text, {"n": 0}

        def write(dest, content):
            if target in Path(dest).name:
                seen["n"] += 1
                if seen["n"] == nth:
                    raise KeyboardInterrupt
            real(dest, content)

        return mock.patch.object(writer, "atomic_write_text", write)

    def test_power_loss_before_the_note_is_written(self):
        self.write(MORNING)
        self.commit(self.client())
        before = self.text()
        with self.crash_at(f"{DAY}.md"), self.assertRaises(KeyboardInterrupt):
            writer.rename_speaker_in_session(self.vault, DAY, "cluster:A", "甲总")
        self.assertEqual(self.text(), before)
        writer.hide_speaker_in_session(self.vault, DAY, "cluster:A", hidden=False)
        self.assertEqual(self.text(), before)

    def test_power_loss_after_the_note_is_written(self):
        self.write(MORNING)
        with mock.patch.object(writer, "settle_session", side_effect=[None, KeyboardInterrupt]), self.assertRaises(KeyboardInterrupt):
            self.commit(self.client())
        self.assertFalse(session_path(self.vault, DAY).exists())
        day_note.append_line(self.vault, DAY, "- **21:00** 重启后说的。")
        writer.rename_speaker_in_session(self.vault, DAY, "cluster:A", "甲总") if load_session(self.vault, DAY) else self.commit(self.client())
        for kept in ("你好我是客户甲。", "这句是隐私请删掉。", "早上先看一遍计划。", "重启后说的。"):
            self.assertEqual(self.text().count(kept), 1, kept)

    def test_damaged_archive_is_set_aside_and_reimport_does_not_duplicate(self):
        self.write(MORNING)
        self.commit(self.client())
        session_path(self.vault, DAY).write_text('{"schema": 3, "files": {"f1"', encoding="utf-8")
        with mock.patch("sys.stderr"):
            self.commit(self.client())
        self.assertEqual(self.text().count("你好我是客户甲。"), 1)
        self.assertEqual(self.text().count("早上先看一遍计划。"), 1)
        self.assertEqual(len(list((self.vault / ".meta").glob("*.broken-*.json"))), 1)

    def test_archive_from_a_newer_version_is_refused(self):
        self.commit(self.client())
        path = session_path(self.vault, DAY)
        path.write_text(path.read_text(encoding="utf-8").replace('"schema":3', '"schema":99'), encoding="utf-8")
        before = self.text()
        with self.assertRaisesRegex(RuntimeError, "升级"):
            self.commit(self.client())
        self.assertEqual(self.text(), before)

    def test_disconnected_disk_is_reported_and_nothing_is_created(self):
        with self.assertRaisesRegex(RuntimeError, "没有连接"):
            writer.commit_batch_to_vault(self.client(), "/Volumes/没有这块盘/日志", use_live_anchor=False)
        self.assertFalse(Path("/Volumes/没有这块盘").exists())

    def test_original_and_previous_versions_are_kept(self):
        self.write(MORNING)
        self.commit(self.client())
        merged = self.text()
        writer.hide_speaker_in_session(self.vault, DAY, "cluster:A")
        self.assertEqual(writer.live_backup_path(self.vault, DAY).read_text(encoding="utf-8"), MORNING)
        self.assertEqual(writer.previous_note_path(self.vault, DAY).read_text(encoding="utf-8"), merged)

    def test_live_engine_appending_during_operations_loses_nothing(self):
        self.write(MORNING)
        self.commit(self.client())
        said = [f"- **2{i // 60}:{i % 60:02d}** 并发第{i}句。" for i in range(60)]
        thread = threading.Thread(target=lambda: [day_note.append_line(self.vault, DAY, ln) for ln in said])
        thread.start()
        for i in range(12):
            writer.hide_speaker_in_session(self.vault, DAY, "cluster:A", hidden=i % 2 == 0)
        thread.join()
        writer.hide_speaker_in_session(self.vault, DAY, "cluster:A", hidden=False)
        for i in range(60):
            self.assertEqual(self.text().count(f"并发第{i}句。"), 1, i)


class TestOldArchive(VaultCase):
    def test_archive_of_version_2_is_upgraded_in_place(self):
        turn = {"id": "t1", "file_id": "f1", "rel_start": 65.0, "rel_end": 72.0, "abs_epoch": at(25, 14, 15, 5),
                "speaker_id": "cluster:A", "speaker_label": "说话人 A", "text": "我是老王。", "confidence": 1.0, "is_self": False}
        gone = turn | {"id": "t2", "rel_start": 90.0, "rel_end": 95.0, "abs_epoch": at(25, 14, 15, 30), "text": "这句被用户删了。"}
        live = {"id": f"live-{DAY}-2", "date_key": DAY, "epoch": at(25, 16, 0, 30), "has_seconds": False, "speaker": None,
                "text": "只有电脑录到。", "raw_line": "- **16:00** 只有电脑录到。"}
        lines = ["- **14:15:05** [说话人 A] 我是老王。", "- **14:15:30** [说话人 A] 这句被用户删了。", "- **16:00** [我] 只有电脑录到。"]
        session = {
            "schema": 2, "date_key": DAY, "tz_name": "Asia/Shanghai", "files": {"f1": {"file_id": "f1", "source_path": "/tmp/f1.mp3"}},
            "speakers": {"cluster:A": {"speaker_id": "cluster:A", "label": "说话人 A", "hidden": False, "clips": [], "centroid": voice(1)}},
            "live_lines": [live], "offline_turns": [turn, gone], "turn_embeddings": {"t1": voice(1)}, "rendered_lines": lines,
        }
        path = session_path(self.vault, DAY)
        path.parent.mkdir()
        path.write_text(json.dumps(session, ensure_ascii=False), encoding="utf-8")
        self.write(f"# {DAY} 语音日志\n\n" + lines[0].replace("老王", "老汪") + "\n" + lines[2] + "\n- **19:30** 新说的。\n")
        db = VoiceprintDB(self.root / "vp.sqlite")
        done = writer.rename_speaker_in_session(self.vault, DAY, "cluster:A", "老汪", voiceprint_db=db)
        self.assertEqual(done["enrolled_samples"], 1)
        self.assertEqual(
            self.text(),
            f"# {DAY} 语音日志\n\n- **14:15:05** [老汪] 我是老汪。\n- **16:00** [我] 只有电脑录到。\n- **19:30** [我] 新说的。\n",
        )


class TestVoiceClips(VaultCase):
    def clip(self, job: str) -> dict:
        path = self.vault / ".meta" / "clips" / job / "cluster_A_1.wav"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"RIFF")
        return {"clip_path": str(path), "rel_start": 0.0, "duration": 3.0, "score": 0.9}

    def test_clips_of_a_replaced_import_are_removed(self):
        first, second = self.clip("job1"), self.clip("job2")
        said = [(0, "cluster:A", "你好。")]
        self.commit(batch("f1", at(25, 10), said, {"cluster:A": 1}, {"cluster:A": [first]}))
        self.commit(batch("f1", at(25, 10), said, {"cluster:A": 7}, {"cluster:A": [second]}))
        self.assertFalse(Path(first["clip_path"]).parent.exists())
        self.assertTrue(Path(second["clip_path"]).exists())


class TestRandomOperations(VaultCase):
    """随机排列「说话、改字、删行、手写、改名、隐藏、校时、重导」，每步之后逐条核对该在的都在、该没的都没。"""

    def test_nothing_is_lost_or_duplicated(self):
        for seed in range(40):
            with self.subTest(seed=seed):
                self.play(random.Random(seed))

    def play(self, rng: random.Random) -> None:
        for path in sorted(self.vault.rglob("*"), reverse=True):
            path.unlink() if path.is_file() else path.rmdir()
        said: dict[str, str] = {}                       # 句子编号 → 它现在应有的写法；空串表示不该出现
        serial = iter(range(100_000))
        files: dict[str, PipelineOutput] = {}
        trail: list[str] = []
        written_since: list[str] = []                   # 上次合并之后引擎新追加的行

        def words() -> str:
            return "".join(chr(0x4E00 + rng.randrange(6000)) for _ in range(12))

        def speak() -> None:
            text = words()
            said[f"live{next(serial)}"] = text
            written_since.append(text)
            day_note.append_line(self.vault, DAY, f"- **{rng.randrange(8, 23):02d}:{rng.randrange(60):02d}** {text}")

        def load(fid: str = "") -> None:
            if not fid:
                fid = f"file{next(serial)}"
                lines = [(i * 40.0, rng.choice(["cluster:A", "cluster:B"]), words()) for i in range(rng.randint(1, 6))]
                voices = {"cluster:A": next(serial), "cluster:B": next(serial)}
                files[fid] = batch(fid, at(25, rng.randrange(8, 20)), lines, voices)
            for t in files[fid].turns:                  # 重新导入：删掉的回来，改定的不变
                said[t.id] = said.get(t.id) or t.text
            self.commit(files[fid])

        def pick() -> str | None:
            shown = [k for k, v in said.items() if v and not k.startswith("手写")]
            return rng.choice(shown) if shown else None

        def fix_word() -> None:
            if key := pick():
                new = said[key][:-3] + words()[:3]
                self.edit(said[key], new)
                said[key] = new

        def delete() -> None:                           # 一行不剩时与「笔记被移走」无法区分，留一行
            if (key := pick()) and len(split_note(self.text())[1]) > 1 + len(written_since):
                self.write("".join(ln for ln in self.text().splitlines(True) if said[key] not in ln))
                said[key] = ""

        def jot() -> None:
            text = words()
            lines = self.text().splitlines(True)
            lines.insert(rng.randint(0, len(lines)), text + "\n")
            self.write("".join(lines))
            said[f"手写{next(serial)}"] = text

        def person() -> str | None:
            session = load_session(self.vault, DAY)
            return rng.choice(sorted(session["speakers"])) if session and session["speakers"] else None

        def rename() -> None:
            if sid := person():
                name = rng.choice(["老王", "小李", "我", "甲总"])
                writer.rename_speaker_in_session(self.vault, DAY, sid, name, enroll_to_db=False)

        def toggle() -> None:
            if sid := person():
                writer.hide_speaker_in_session(self.vault, DAY, sid, hidden=True)
                writer.hide_speaker_in_session(self.vault, DAY, sid, hidden=False)

        def retime() -> None:
            fid = rng.choice(sorted(files))
            if fid in load_session(self.vault, DAY)["files"]:
                writer.recalibrate_file_time(self.vault, DAY, fid, at(25, rng.randrange(8, 20)))

        load()
        steps = [speak, speak, load, lambda: load(rng.choice(sorted(files))), fix_word, delete, jot, rename, toggle, retime]
        names = ["说话", "说话", "导入", "重导", "改字", "删行", "手写", "改名", "隐藏", "校时"]
        for _ in range(40):
            i = rng.randrange(len(steps))
            try:
                steps[i]()
            except KeyError:                            # 说话人或录音名下的句子刚被删光
                self.assertIn(names[i], ("改名", "隐藏", "校时"))
            trail.append(names[i])
            if names[i] in ("导入", "重导"):
                written_since.clear()
            text = self.text()
            for key, want in said.items():
                if want:
                    self.assertEqual(text.count(want), 1, f"{key} 应出现一次；操作：{trail}")
            known = len(split_note(text)[1])
            self.assertEqual(known, sum(1 for k, v in said.items() if v and not k.startswith("手写")), f"多出或少了行；操作：{trail}")


if __name__ == "__main__":
    unittest.main()
