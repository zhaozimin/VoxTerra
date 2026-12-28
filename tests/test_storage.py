#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 标准库 unittest/tempfile/threading/stat；被测模块 voicelog/storage、voicelog/config_store、voicelog/day_note
[OUTPUT]: 可执行测试套件——覆盖原子写与文件锁、config.yaml 局部改写与坏文件回退、当天笔记的追加与备用笔记并回
[POS]: tests/ 的落盘底座行为锚点测试；全部在临时目录内，不触网、不碰真实配置与笔记
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "voicelog"))

import config_store  # noqa: E402
import day_note  # noqa: E402
import storage  # noqa: E402

DAY = "2026-12-25"


class TempDirCase(unittest.TestCase):
    """每个用例独占一个临时目录，数据目录也指到里面，锁文件不落进真实数据目录。"""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        env = mock.patch.dict(os.environ, {"VOICELOG_DATA_DIR": str(self.root / "data")})
        env.start()
        self.addCleanup(env.stop)


class TestStorage(TempDirCase):
    def test_settings_live_in_the_data_folder_unless_run_from_source(self):
        source = Path(storage.__file__).resolve().parent
        self.assertEqual(storage.app_dir(), self.root / "data")                     # 指定了数据目录
        with mock.patch.dict(os.environ, {"VOICELOG_DATA_DIR": ""}):
            self.assertEqual(storage.app_dir(), source)                             # 源码运行
            with mock.patch.object(sys, "frozen", True, create=True):               # 安装版
                self.assertEqual(storage.app_dir(), Path.home() / "Library/Application Support/VoiceLog")

    def test_atomic_write_keeps_mode_and_leaves_no_temp_file(self):
        f = self.root / "a.md"
        f.write_text("旧", encoding="utf-8")
        f.chmod(0o640)
        storage.atomic_write_text(f, "新")
        self.assertEqual(f.read_text(encoding="utf-8"), "新")
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o640)
        self.assertEqual([p.name for p in self.root.iterdir()], ["a.md"])

    def test_new_file_follows_umask_so_other_tools_can_read_it(self):
        old = os.umask(0o022)
        try:
            storage.atomic_write_text(self.root / "b.md", "x")
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE((self.root / "b.md").stat().st_mode), 0o644)

    def test_failed_write_keeps_the_original(self):
        f = self.root / "a.md"
        f.write_text("旧", encoding="utf-8")
        with mock.patch("storage.os.replace", side_effect=OSError("磁盘满")), self.assertRaises(OSError):
            storage.atomic_write_text(f, "新")
        self.assertEqual(f.read_text(encoding="utf-8"), "旧")
        self.assertEqual([p.name for p in self.root.iterdir()], ["a.md"])

    def test_lock_is_exclusive_and_reports_timeout(self):
        lock = self.root / "x.lock"
        with storage.file_lock(lock) as first:
            self.assertTrue(first)
            with storage.file_lock(lock, timeout=0.1) as second:
                self.assertFalse(second)
        with storage.file_lock(lock, timeout=0.1) as third:
            self.assertTrue(third)

    def test_unmounted_volume_is_not_ready(self):
        self.assertFalse(storage.volume_ready("/Volumes/没有这块盘/日志"))
        self.assertTrue(storage.volume_ready(self.root))


CONFIG = """# 时区
timezone: "Asia/Shanghai"   # 决定写进哪天的笔记
vad_threshold: 0.5
terms:
  - "言壤"
  # 下面这个常被听错
  - "Obsidian"

replace:
  "延绕": "言壤"
muted: false
"""


class TestConfigStore(TempDirCase):
    def setUp(self):
        super().setUp()
        self.path = self.root / "config.yaml"
        self.path.write_text(CONFIG, encoding="utf-8")

    def test_changes_only_the_given_keys(self):
        config_store.save(self.path, {"vad_threshold": 0.35, "terms": ["言壤", "C++: 指南", "#井号"]})
        text = self.path.read_text(encoding="utf-8")
        data = yaml.safe_load(text)
        self.assertEqual(data["vad_threshold"], 0.35)
        self.assertEqual(data["terms"], ["言壤", "C++: 指南", "#井号"])
        self.assertEqual(data["replace"], {"延绕": "言壤"})
        for kept in ("# 时区", "# 决定写进哪天的笔记", "muted: false"):
            self.assertIn(kept, text)

    def test_missing_key_is_added(self):
        config_store.save(self.path, {"vault_path": "/tmp/日 志", "speaker_gate": True})
        data, err = config_store.load(self.path)
        self.assertEqual((data["vault_path"], data["speaker_gate"], err), ("/tmp/日 志", True, ""))

    def test_values_survive_a_round_trip(self):
        for value in ("a: b", "- 开头", "yes", "3.5", "引号\"与'", "多\n行", "", "尾空格 ", "\u2028", None, False, 7, 0.25,
                      [], {}, ["是", "null", "1"], {"9": "九", "a:b": "c#d", "空": ""}):
            with self.subTest(value=value):
                config_store.save(self.path, {"probe": value})
                self.assertEqual(config_store.load(self.path)[0]["probe"], value)

    def test_broken_file_falls_back_to_last_good_and_is_never_overwritten(self):
        config_store.load(self.path)
        broken = CONFIG.replace('  - "言壤"', '  - "言壤')
        self.path.write_text(broken, encoding="utf-8")
        data, err = config_store.load(self.path)
        self.assertEqual(data["timezone"], "Asia/Shanghai")
        self.assertIn("行附近格式有误", err)
        with self.assertRaises(config_store.ConfigError):
            config_store.save(self.path, {"muted": True})
        self.assertEqual(self.path.read_text(encoding="utf-8"), broken)

    def test_two_writers_do_not_lose_each_others_keys(self):
        def writer(key):
            for i in range(15):
                config_store.save(self.path, {key: i})

        threads = [threading.Thread(target=writer, args=(k,)) for k in ("a_key", "b_key", "c_key")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        data, _ = config_store.load(self.path)
        self.assertEqual((data["a_key"], data["b_key"], data["c_key"]), (14, 14, 14))

    def test_number_rejects_text_and_nan(self):
        cfg = {"a": "0.4", "b": "很多", "c": float("nan"), "d": None, "e": 3.9}
        self.assertEqual(config_store.number(cfg, "a", 1.0), 0.4)
        self.assertEqual(config_store.number(cfg, "b", 1.0), 1.0)
        self.assertEqual(config_store.number(cfg, "c", 1.0), 1.0)
        self.assertEqual(config_store.number(cfg, "d", 1.0), 1.0)
        self.assertEqual(config_store.number(cfg, "e", 5, int), 3)


class TestDayNote(TempDirCase):
    def setUp(self):
        super().setUp()
        self.vault = self.root / "vault"
        self.note = self.vault / f"{DAY}.md"

    def test_first_line_brings_the_title(self):
        day_note.append_line(self.vault, DAY, "- **09:00** 早。")
        self.assertEqual(self.note.read_text(encoding="utf-8"), f"# {DAY} 语音日志\n\n- **09:00** 早。\n")

    def test_append_repairs_a_missing_final_newline(self):
        self.vault.mkdir()
        self.note.write_text("# 标题\n\n- **09:00** 早。", encoding="utf-8")
        day_note.append_line(self.vault, DAY, "- **09:05** 开会。")
        self.assertTrue(self.note.read_text(encoding="utf-8").endswith("- **09:00** 早。\n- **09:05** 开会。\n"))

    def test_parallel_appends_never_interleave(self):
        lines = [f"- **10:{i:02d}** " + "字" * 400 + str(i) for i in range(40)]
        threads = [threading.Thread(target=day_note.append_line, args=(self.vault, DAY, ln)) for ln in lines]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        got = self.note.read_text(encoding="utf-8").splitlines()[2:]
        self.assertEqual(sorted(got), sorted(lines))

    def test_unmounted_volume_raises_instead_of_creating_a_ghost_folder(self):
        with self.assertRaises(OSError):
            day_note.append_line("/Volumes/没有这块盘/日志", DAY, "- **09:00** 早。")
        self.assertFalse(Path("/Volumes/没有这块盘").exists())

    def test_live_line_never_spans_two_lines(self):
        import datetime as dt

        self.assertEqual(day_note.live_line(dt.datetime(2026, 12, 25, 9, 5), "一\n二  三"), "- **09:05** 一 二 三")

    def test_log_time_rejects_impossible_or_empty_lines(self):
        self.assertEqual(day_note.parse_log_time("- **14:15:08** [我] 好"), 14 * 3600 + 15 * 60 + 8)
        for bad in ("- **25:00** 好", "- **09:61** 好", "- **09:00** ", "- 09:00 好", "普通文字"):
            self.assertIsNone(day_note.parse_log_time(bad), bad)

    def test_fallback_note_is_merged_back_in_time_order(self):
        fallback = self.root / "fallback"
        fallback.mkdir()
        self.vault.mkdir()
        self.note.write_text(f"# {DAY} 语音日志\n\n- **09:00** 早。\n    手写批注\n- **18:00** 晚。\n", encoding="utf-8")
        (fallback / f"{DAY}.md").write_text(
            f"# {DAY} 语音日志\n\n- **12:00** 午一。\n- **12:01** 午二。\n", encoding="utf-8"
        )
        (fallback / "2026-12-26.md").write_text("# 2026-12-26 语音日志\n\n- **08:00** 次日。\n", encoding="utf-8")
        self.assertEqual(day_note.merge_back(fallback, self.vault), 3)
        self.assertEqual(
            self.note.read_text(encoding="utf-8"),
            f"# {DAY} 语音日志\n\n- **09:00** 早。\n    手写批注\n- **12:00** 午一。\n- **12:01** 午二。\n- **18:00** 晚。\n",
        )
        self.assertIn("次日。", (self.vault / "2026-12-26.md").read_text(encoding="utf-8"))
        self.assertEqual(list(fallback.iterdir()), [])
        self.assertEqual(day_note.merge_back(fallback, self.vault), 0)

    def test_fallback_is_kept_while_the_vault_is_offline(self):
        fallback = self.root / "fallback"
        fallback.mkdir()
        (fallback / f"{DAY}.md").write_text("- **12:00** 午。\n", encoding="utf-8")
        self.assertEqual(day_note.merge_back(fallback, "/Volumes/没有这块盘/日志"), 0)
        self.assertTrue((fallback / f"{DAY}.md").is_file())

    def test_append_waits_for_a_rewrite_in_progress(self):
        self.vault.mkdir()
        self.note.write_text("# 标题\n\n- **09:00** 早。\n", encoding="utf-8")
        entered = threading.Event()

        def rewrite():
            with day_note.note_lock():
                text = self.note.read_text(encoding="utf-8")
                entered.set()
                time.sleep(0.3)
                storage.atomic_write_text(self.note, text.replace("早。", "早安。"))

        t = threading.Thread(target=rewrite)
        t.start()
        entered.wait()
        day_note.append_line(self.vault, DAY, "- **09:05** 期间说的。")
        t.join()
        text = self.note.read_text(encoding="utf-8")
        self.assertIn("早安。", text)
        self.assertIn("期间说的。", text)


if __name__ == "__main__":
    unittest.main()
