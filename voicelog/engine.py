#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 settings / recorder / model_center / bridge / day_note 各司其职的部件；依赖 update_check 查新版、
         storage 的 data_dir / file_lock、microphone 的授权查询
[OUTPUT]: 对外提供 VERSION、Engine、setup_log
[POS]: 一台实时引擎：把设置、录音、模型、笔记接在一起，执行界面发来的命令，并定时写出界面要显示的状态。
       两种外壳(voicelog_menubar.py 的菜单栏与无界面)各持有一台，自己不含业务。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import datetime as dt
import logging
import logging.handlers
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import microphone
import update_check
from asr import model_missing
from bridge import Bridge
from config_store import number
from day_note import LiveNotebook, note_path
from model_center import ModelCenter
from recorder import Recorder
from settings import Params, Settings, parse_keywords
from storage import data_dir

VERSION = "2.1"

log = logging.getLogger("voicelog")

# 安装版的应用包在签名后只读，配置、日志、模型都写在用户数据目录；源码运行时放在代码旁边，
# 除非用 VOICELOG_DATA_DIR 指定了别处。与 SwiftUI 界面通信的文件总在 data_dir()，两种形态位置相同。
RESOURCES = Path(getattr(sys, "_MEIPASS", "") or Path(__file__).resolve().parent)
_INSTALLED = getattr(sys, "frozen", False) or bool(os.environ.get("VOICELOG_DATA_DIR", "").strip())
DATA = data_dir() if _INSTALLED else RESOURCES


def setup_log(folder: Path) -> Path:
    """出错日志写进 folder/err.log，满 1 MB 换一份，只留上一份。返回日志所在目录。"""
    folder.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        folder / "err.log", maxBytes=1 << 20, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s"))
    log.handlers[:] = [handler]
    log.setLevel(logging.INFO)
    log.propagate = False
    return folder


class DayTally:
    """今天记下多少句、滤掉多少句。换日自动归零；引擎当天重启，从上次写出的状态接着数。"""

    def __init__(self, last: dict[str, Any]):
        self._lock = threading.Lock()
        self._day = str(last.get("today_key") or "")
        self._kept, self._dropped = number(last, "count", 0, int), number(last, "dropped", 0, int)

    def _turn_to(self, day: str) -> None:
        if day != self._day:
            self._day, self._kept, self._dropped = day, 0, 0

    def add(self, day: str, kept: bool) -> None:
        with self._lock:
            if day < self._day:             # 午夜前说的话，午夜后才识别完
                return
            self._turn_to(day)
            self._kept += kept
            self._dropped += not kept

    def read(self, today: str) -> tuple[int, int]:
        with self._lock:
            self._turn_to(today)
            return self._kept, self._dropped


class Engine:
    def __init__(self, data: Path = DATA, bridge: Path | None = None):
        self.data = data
        config = data / "config.yaml"
        template = RESOURCES / "config.example.yaml"
        if not config.exists() and template.exists():
            data.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(template, config)
        self.state: dict[str, Any] = {"count": 0, "dropped": 0, "live": False}
        self.settings = Settings(config)
        self.bridge = Bridge(bridge or data_dir())
        self.models = ModelCenter(data / "models", self.settings, self.state)
        self.notebook = LiveNotebook(lambda: (self.settings.vault, self.settings.fallback))
        self._tally = DayTally(self.bridge.last_state())
        self.recorder = Recorder(self.settings, self.state, self.notebook, model=lambda: self.models.current,
                                 count=lambda when, kept: self._tally.add(self._day(self.settings.at(when)), kept))
        self.state.update(update_checking=False, update_checked=False, update_latest=None, update_failed=False,
                          vault_rejected="")

    @staticmethod
    def _day(when: dt.datetime) -> str:
        return f"{when:%Y-%m-%d}"

    @property
    def today_note(self) -> Path:
        return note_path(self.settings.vault, self._day(self.settings.now()))

    # ---------------- 起停 ----------------
    def start(self) -> None:
        microphone.ask_permission()
        self.recorder.start()
        threading.Thread(target=self._housekeep, daemon=True, name="housekeep").start()

    def stop(self, timeout: float) -> None:
        """先关麦克风，再把听到的识别完、写完，超时为止；最后写一份「已停」的状态。"""
        if not self.recorder.close(timeout):
            log.error("退出时还有约 %.0f 秒声音没识别完", self.recorder.backlog_sec)
        self.notebook.settle()
        self.publish(running=False)

    def _housekeep(self) -> None:
        trouble = ""
        while True:
            try:
                time.tzset()                            # 跟随系统时区时，人换了地方就改记当地时间
                self.state["sink"] = self.notebook.settle()
                trouble = ""
            except Exception as e:
                if str(e) != trouble:                   # 每半分钟一次，同样的原因只记一回
                    log.exception("备用笔记没能并回保存位置")
                trouble = str(e)
            time.sleep(30)

    # ---------------- 界面看到的状态 ----------------
    def refresh(self) -> None:
        """每拍调用：读进别人改过的配置，把计数与麦克风状态放进 state。"""
        if self.settings.refresh():
            self.recorder.retune()
        self.state["count"], self.state["dropped"] = self._tally.read(self._day(self.settings.now()))
        self.state["live"] = self.recorder.live

    def issue(self) -> tuple[str, str]:
        """此刻最该让用户知道的一个问题：(代号, 细节)。一切正常时为空。界面按代号给出说法。"""
        st, rec = self.state, self.recorder
        if microphone.permission_denied():
            return "mic_denied", ""
        if not rec.live and st["err"]:
            return "mic_lost", st["err"]
        if model_missing(self.models.current) and not st["model_dl"]:
            return "model_missing", ""
        if st["asr_error"]:
            return "asr_failed", st["asr_error"]
        if st["sink"] == "memory":
            return "not_saved", str(self.settings.vault)
        if st["sink"] == "fallback":
            return "on_fallback", str(self.settings.vault)
        if rec.mic_silent and not rec.muted:
            return "mic_silent", ""
        if st["vault_rejected"]:
            return "vault_rejected", st["vault_rejected"]
        if self.settings.problem:
            return "config_problem", self.settings.problem
        if st["mic_missing"]:
            return "mic_substitute", st["mic_missing"]
        return "", ""

    def publish(self, running: bool = True) -> None:
        """写出 state.json。字段与 mac/Sources/YanRang/Engine.swift 的 StateDTO 一一对应。"""
        st, rec, s = self.state, self.recorder, self.settings
        code, detail = self.issue()
        self.bridge.publish({
            "schema": 2,
            "heartbeat": time.time() if running else 0,
            "pid": os.getpid(),
            "version": VERSION,
            "muted": rec.muted,
            "live": running and rec.live,
            "backlog_sec": round(rec.backlog_sec, 1),
            "count": st["count"], "dropped": st["dropped"],
            "sink": st["sink"],
            "issue": {"code": code, "detail": detail},
            "today_key": self._day(s.now()),
            "today_file": str(self.today_note),
            "model": {
                "ready": not model_missing(self.models.current), "name": Path(self.models.current).name,
                "managed": self.models.managed,
                "downloading": st["model_dl"], "dl_id": st["model_dl_id"], "pct": st["model_pct"],
                "result": st["model_result"], "result_id": st["model_result_id"],
            },
            "speaker": {
                "enrolled": st["enrolled"], "gate_on": rec.speaker_on, "error": rec.speaker.last_err,
                "last_score": st["last_score"], "threshold": s.params.speaker_threshold,
                "enrolling": st["enrolling"], "enroll_progress": st["enroll_progress"],
                "enroll_voiced": st["enroll_voiced"], "enroll_quality": st["enroll_quality"],
                "enroll_result": st["enroll_result"], "enroll_error": st["enroll_error"],
            },
            "update": {
                "checking": st["update_checking"], "checked": st["update_checked"],
                "failed": st["update_failed"], "latest": st["update_latest"],
            },
            "paths": {
                "data_dir": str(self.data), "vault": str(s.vault),
                "fallback": str(s.fallback), "config": str(s.path),
            },
            "settings": s.view(),
        })

    # ---------------- 界面发来的命令 ----------------
    def execute(self, name: str, args: dict[str, Any]) -> None:
        """执行一条命令。命令名与 Engine.swift 里 send 的写法一一对应。"""
        handler = getattr(self, f"_do_{name}", None)
        if handler is None:
            log.error("不认识的命令 %r", name)
            return
        try:
            handler(**args)
        except Exception:                               # 一条命令出错，不能让引擎停下
            log.exception("命令 %s 没能执行", name)

    def _change(self, **values: Any) -> None:
        self.settings.change(**values)
        self.recorder.retune()

    def _do_pause(self) -> None:
        self.recorder.muted = True

    def _do_resume(self) -> None:
        self.recorder.muted = False

    def _do_speaker_gate(self, on: bool) -> None:
        self._change(speaker_gate=bool(on))

    def _do_enroll(self) -> None:
        self.recorder.enroll()

    def _do_cancel_enroll(self) -> None:
        self.recorder.cancel_enroll()

    def _do_set_vault(self, path: str) -> None:
        self.state["vault_rejected"] = "" if self.settings.set_vault(path) else path

    def _do_set_timezone(self, tz: str) -> None:
        self._change(timezone=tz)

    def _do_set_language(self, ui: str | None = None, primary: str | None = None,
                         secondary: str | None = None) -> None:
        chosen = {"ui_language": ui, "primary_language": primary, "secondary_language": secondary}
        self._change(**{k: v for k, v in chosen.items() if v is not None})

    def _do_save_keywords(self, text: str) -> None:
        rules, terms = parse_keywords(text)
        self._change(replace=rules, terms=terms)

    def _do_set_params(self, **values: float) -> None:
        cast = asdict(Params.read(values))              # 界面传来的都是小数，按各项本来的类型存
        self._change(**{k: v for k, v in cast.items() if k in values})

    def _do_model_download(self, id: str) -> None:
        self.models.download(id)

    def _do_model_cancel(self) -> None:
        self.models.cancel()

    def _do_model_use(self, id: str) -> None:
        self.models.use(id)

    def _do_model_delete(self, id: str) -> None:
        self.models.delete(id)

    def _do_open_config(self) -> None:
        subprocess.run(["open", "-t", str(self.settings.path)], check=False)

    def _do_check_update(self) -> None:
        """查有没有新版。只在用户点了「检查更新」时联网。"""
        if self.state["update_checking"]:
            return
        self.state["update_checking"] = True
        threading.Thread(target=self._check_update, daemon=True).start()

    def _check_update(self) -> None:
        latest = os.environ.get("VOICELOG_FAKE_LATEST") or update_check.latest_version()    # 前者供本机演练更新流程
        newer = latest if latest and update_check.is_newer(latest, VERSION) else None
        self.state.update(update_checking=False, update_checked=True, update_failed=not latest, update_latest=newer)
