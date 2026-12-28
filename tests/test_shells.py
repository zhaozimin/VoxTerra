#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 标准库 unittest/subprocess/signal、rumps 与 AppKit(仅 macOS)；依赖 tests/engine_case 与 fake_audio 的场景；
         被测模块 voicelog 的 menubar_shell / main_window / voicelog_menubar
[OUTPUT]: 可执行测试套件——菜单栏外壳逐个动作走查；无界面外壳以真实子进程验证单实例、收尾退出、跟随界面退出
[POS]: tests/ 的引擎外壳行为锚点测试；界面调用全部换成替身，不弹窗、不进 Dock、不开真麦克风
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from engine_case import ROOT, RecorderCase, TempDirCase, wait_until  # noqa: E402  先导入它：它负责把 voicelog 加进搜索路径

import engine as engine_module  # noqa: E402
from engine import Engine  # noqa: E402
from fake_audio import FakeMic, hush, say  # noqa: E402


# ============================================================================
#  菜单栏外壳：每个菜单动作都走一遍，界面调用全部换成替身，不弹窗、不进 Dock
# ============================================================================
@unittest.skipUnless(sys.platform == "darwin", "rumps 仅 macOS")
class TestMenubarShell(RecorderCase):
    CONFIG = 'ui_language: "zh"\n'

    def setUp(self):
        super().setUp()
        import menubar_shell
        import rumps
        import ui_common

        self.shell = menubar_shell
        self.alert = mock.Mock(return_value=1)
        self.opened = mock.Mock()
        for p in (mock.patch.object(rumps, "alert", self.alert),
                  mock.patch.object(rumps, "notification", mock.Mock()),
                  mock.patch.object(rumps, "quit_application", mock.Mock()),
                  mock.patch.object(ui_common, "floor_regular", lambda: None),
                  mock.patch.object(menubar_shell.subprocess, "run", self.opened),
                  mock.patch.object(engine_module.subprocess, "run", self.opened),
                  mock.patch.object(menubar_shell, "ONBOARD_FLAG", self.dir / ".onboarded"),
                  mock.patch.object(menubar_shell, "Engine", lambda: Engine(self.dir, self.dir)),
                  mock.patch.dict(os.environ, {"VOICELOG_FLAVOR": "full"})):
            p.start()
            self.addCleanup(p.stop)
        self.errors = []
        for name in ("exception", "error"):
            p = mock.patch.object(menubar_shell.log, name, lambda *a, **k: self.errors.append((a, sys.exc_info()[1])))
            p.start()
            self.addCleanup(p.stop)
        self.app = menubar_shell.VoiceLogApp()
        self.addCleanup(self.app.rec.close, 5)
        self.assertIsNotNone(self.app.main_win, self.errors)
        self.app.main_win.show = mock.Mock()
        self.assertTrue(wait_until(lambda: FakeMic.current))

    def tick(self):
        self.app.tick(None)
        self.assertEqual(self.errors, [])

    def test_every_menu_action(self):
        app = self.app
        self.tick()
        self.assertIn("欢迎", str(self.alert.call_args_list[0]))
        FakeMic.current.feed(self.app.engine.settings.now().timestamp() - 5, say(1, 1), hush(1))
        self.assertTrue(wait_until(lambda: app.engine.today_note.exists()))
        self.tick()
        self.assertIn("1", app.count_item.title)
        app.toggle(app.toggle_item)
        self.assertTrue(app.rec.muted)
        self.tick()
        for items, pick, read in ((app._ui_lang_items, app.pick_lang, "ui_language"),
                                  (app._primary_items, app.pick_primary, "primary_language"),
                                  (app._secondary_items, app.pick_secondary, "secondary_language"),
                                  (app._tz_items, app.pick_tz, "timezone")):
            code = "Asia/Tokyo" if read == "timezone" else "en"
            pick(items[code])
            self.assertEqual(getattr(app.engine.settings, read), code)
        app.toggle_speaker(None)                                    # 还没注册：只提示，不打开
        self.assertFalse(app.rec.speaker_on)
        app.state["enrolled"], app.rec.speaker.ref = True, np.ones(192)
        app.toggle_speaker(None)
        self.assertTrue(app.rec.speaker_on)
        with mock.patch.object(self.shell, "choose_folder", return_value=str(self.dir / "新位置")):
            app.pick_vault(None)
        app.open_note(None)
        self.assertEqual(self.opened.call_args[0][0], ["open", str(app.engine.today_note)])
        self.assertTrue(app.engine.today_note.read_text(encoding="utf-8").startswith("# "))
        app.open_config(None)
        app.do_model(None)
        with mock.patch.object(self.shell.SettingsWindow, "run_modal",
                               lambda self: ("save", {"vad_threshold": 0.7})):
            app.do_settings(None)
        self.assertEqual(app.engine.settings.params.vad_threshold, 0.7)
        with mock.patch.object(engine_module.release_policy, "fetch_manifest", return_value=(None, "offline")), \
                mock.patch.object(engine_module.update_check, "latest_version", return_value="0.1"):
            app.do_update(None)
            self.assertTrue(wait_until(lambda: app.state["update_checked"]))
        self.tick()
        app.quit_app(None)
        self.assertEqual(self.errors, [])

    def test_commands_from_the_other_window(self):
        for i, order in enumerate(({"cmd": "pause"}, {"cmd": "set_vault", "args": {"path": str(self.dir / "乙")}})):
            (self.dir / "commands" / f"{i}.json").write_text(json.dumps(order), encoding="utf-8")
        self.tick()
        self.assertTrue(self.app.rec.muted)
        self.assertTrue(str(self.app.engine.settings.vault).endswith("乙"))
        self.assertTrue((self.dir / "state.json").exists())

    def test_every_page_of_the_main_window(self):
        FakeMic.current.feed(self.app.engine.settings.now().timestamp() - 5, say(1, 1), hush(1))
        self.assertTrue(wait_until(lambda: self.app.engine.today_note.exists()))
        win = self.app.main_win
        for key in list(win._nav):
            win.select(key)
            win.refresh()
        self.assertIn("第1句话", str(win._feed_tv.string()))
        win._reload_history()
        self.assertIn("第1句话", str(win._hist_tv.string()))
        win._save_settings()
        self.assertIn("✓", str(win._set_saved.stringValue()))
        self.assertEqual(self.errors, [])


# ============================================================================
#  整个进程：单实例、收尾、跟随界面退出
# ============================================================================
_HOST = """
import sys, threading, time
sys.path[:0] = [{voicelog!r}, {tests!r}]
import asr, microphone, recorder
from fake_audio import FakeMic, LoudIsVoice, T0, hush, listen, say
recorder.Microphone, recorder.load_silero_vad = FakeMic, LoudIsVoice
microphone.ask_permission, microphone.permission_denied = (lambda: None), (lambda: False)
def slow(*a):
    time.sleep(1.0)
    return listen(*a)
asr.transcribe, asr.model_missing = slow, lambda model: False
def play():
    while not FakeMic.current: time.sleep(0.02)
    FakeMic.current.feed(T0, say(1, 1), hush(1), say(2, 1))
    print("played", flush=True)
threading.Thread(target=play, daemon=True).start()
import voicelog_menubar
voicelog_menubar.setup_log(voicelog_menubar.DATA / "logs")
sys.exit(voicelog_menubar.HeadlessApp().run())
"""


class TestProcess(TempDirCase):
    def setUp(self):
        super().setUp()
        (self.dir / "config.yaml").write_text(
            f'vault_path: "{self.dir / "日志"}"\ntimezone: "Asia/Shanghai"\n', encoding="utf-8")

    def launch(self, **env):
        code = _HOST.format(voicelog=str(ROOT / "voicelog"), tests=str(ROOT / "tests"))
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             env={**os.environ, "VOICELOG_HEADLESS": "1", **env})
        self.addCleanup(p.stdout.close)
        self.addCleanup(lambda: p.poll() is None and (p.kill(), p.wait()))
        return p

    def state(self):
        try:
            return json.loads((self.dir / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def note(self):
        path = self.dir / "日志" / "2026-05-20.md"
        return re.findall(r"第\d句话。", path.read_text(encoding="utf-8")) if path.exists() else []

    def test_quitting_writes_what_was_heard_and_a_second_engine_waits(self):
        first = self.launch()
        self.assertEqual(first.stdout.readline().strip(), "played")
        self.assertTrue(wait_until(lambda: self.state().get("pid") == first.pid))
        second = self.launch()
        time.sleep(1.0)
        self.assertIsNone(second.poll(), "上一台还没走，等着")
        first.send_signal(signal.SIGTERM)
        self.assertEqual(first.wait(15), 0)
        self.assertEqual(self.note(), ["第1句话。", "第2句话。"])
        self.assertTrue(wait_until(lambda: self.state().get("pid") == second.pid and self.state()["heartbeat"]))
        second.send_signal(signal.SIGTERM)
        self.assertEqual(second.wait(15), 0)
        self.assertEqual(self.state()["heartbeat"], 0, "停下后状态要写明，界面不能再显示在听")

    def test_leaves_when_the_app_that_started_it_is_gone(self):
        orphan = self.launch(VOICELOG_PARENT_PID="1", VOICELOG_START_MUTED="1")
        self.assertEqual(orphan.wait(15), 0)


if __name__ == "__main__":
    unittest.main()
