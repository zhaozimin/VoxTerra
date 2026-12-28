#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 settings / recorder / model_center / bridge / day_note 各司其职的部件；依赖 release_policy /
         hot_patch / auto_update / schema_guard / update_check 完成热更新、强更版本管理与应用内整包更新；
         依赖 storage 的 app_dir / data_dir、microphone 的授权查询、diarize.models 的分声模型就绪判定
[OUTPUT]: 对外提供 VERSION、Engine、setup_log
[POS]: 一台实时引擎：把设置、录音、模型、笔记与版本治理接在一起，执行界面发来的命令，并定时写出界面要显示的状态。
       两种外壳(voicelog_menubar.py 的菜单栏与无界面)各持有一台，自己不含业务。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import contextlib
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

import auto_update
import hot_patch
import microphone
import release_policy
import schema_guard
import update_check
from asr import model_missing
from bridge import Bridge
from config_store import number
from day_note import LiveNotebook, note_path
from diarize.models import diarize_models_ready
from model_center import ModelCenter
from recorder import Recorder
from settings import Params, Settings, parse_keywords
from storage import app_dir, data_dir

VERSION = "2.2"
_POLICY_RECHECK_SEC = 6 * 3600.0

log = logging.getLogger("voicelog")

RESOURCES = Path(getattr(sys, "_MEIPASS", "") or Path(__file__).resolve().parent)      # 随应用包附带的只读文件
DATA = app_dir()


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
        self.restart_requested = False
        self._update_cancel = threading.Event()
        self._update_lock = threading.Lock()
        self._policy: dict[str, Any] = {}
        self._last_policy_check = 0.0

        schema_ok, schema_err = schema_guard.check_and_migrate(data, VERSION)
        self._schema_blocked = not schema_ok
        self._schema_err = schema_err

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
        self.state.update(
            update_checking=False,
            update_checked=False,
            update_latest=None,
            update_failed=False,
            update_mode="none",
            update_patch_id=hot_patch.active_patch_id(),
            update_patch_available="",
            update_patch_notes="",
            update_app_notes="",
            update_force_title="",
            update_force_message="",
            update_stage="idle",
            update_pct=0,
            update_error="",
            update_release_url=f"https://github.com/{update_check.REPO}/releases/latest",
            vault_rejected="",
        )
        # 启动前先恢复本地缓存的强更策略或本地架构版本守卫：离线时也挡住已宣布停服的老版本
        cached = release_policy.load_cached_policy(
            VERSION,
            installed_patch=hot_patch.active_patch_id(),
            rolled_back_patch=hot_patch.rolled_back_patch_id(data_root=data),
            data_root=data,
        )
        if cached:
            self._apply_policy(cached, mark_checked=False)
        if self._schema_blocked:
            self.state.update(
                update_mode="force",
                update_force_title=f"本机数据架构高于 v{VERSION}",
                update_force_message=self._schema_err,
            )
            self.recorder.muted = True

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
        if os.environ.get("VOICELOG_DISABLE_AUTO_CHECK") != "1":
            self._launch_policy_check(silent=True)
        threading.Thread(target=self._housekeep, daemon=True, name="housekeep").start()

    def stop(self, timeout: float) -> None:
        """先关麦克风，再把听到的识别完、写完，超时为止；最后写一份「已停」的状态。"""
        self._update_cancel.set()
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
                if (os.environ.get("VOICELOG_DISABLE_AUTO_CHECK") != "1"
                        and time.monotonic() - self._last_policy_check >= _POLICY_RECHECK_SEC):
                    self._launch_policy_check(silent=True)
                trouble = ""
            except Exception as e:
                if str(e) != trouble:                   # 每半分钟一次，同样的原因只记一回
                    log.exception("备用笔记没能并回保存位置")
                trouble = str(e)
            time.sleep(30)

    # ---------------- 界面看到的状态 ----------------
    def refresh(self) -> None:
        """每拍调用：读进别人改过的配置与声纹，把计数与麦克风状态放进 state。"""
        if self.settings.refresh():
            self.recorder.retune()
        self.recorder.speaker.refresh()
        self.state["enrolled"] = self.recorder.speaker.enrolled
        self.state["count"], self.state["dropped"] = self._tally.read(self._day(self.settings.now()))
        self.state["live"] = self.recorder.live
        self.state["update_patch_id"] = hot_patch.active_patch_id()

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
        if rec.speaker_on and rec.speaker.enrolled and rec.speaker.last_err:
            return "gate_down", rec.speaker.last_err
        if st["vault_rejected"]:
            return "vault_rejected", st["vault_rejected"]
        if self.settings.problem:
            return "config_problem", self.settings.problem
        if st["mic_missing"]:
            return "mic_substitute", st["mic_missing"]
        return "", ""

    def publish(self, running: bool = True) -> None:
        """写出 state.json。字段以 tests/contract/state.json 为准，界面那边由 Bridge.swift 的 EngineState 读。"""
        st, rec, s = self.state, self.recorder, self.settings
        code, detail = self.issue()
        today = self._day(s.now())
        can_self, self_note = auto_update.can_self_update(auto_update.current_app_bundle())
        self.bridge.publish({
            "schema": 2,
            "done": self.bridge.done,
            "heartbeat": time.time() if running else 0,
            "pid": os.getpid(),
            "version": VERSION,
            "muted": rec.muted,
            "live": running and rec.live,
            "backlog_sec": round(rec.backlog_sec, 1),
            "count": st["count"], "dropped": st["dropped"],
            "sink": st["sink"],
            "issue": {"code": code, "detail": detail},
            "today_key": today,
            "today_file": str(note_path(s.fallback if st["sink"] == "fallback" else s.vault, today)),
            "model": {
                "ready": not model_missing(self.models.current),
                "id": self.models.current_id, "name": Path(self.models.current).name,
                "downloaded": self.models.downloaded, "diarize_ready": diarize_models_ready(),
                "dl_id": st["model_dl_id"], "pct": st["model_pct"],
                "result": st["model_result"], "result_id": st["model_result_id"],
            },
            "speaker": {"enrolled": st["enrolled"], "gate_on": rec.speaker_on},
            "update": {
                "checking": st["update_checking"],
                "checked": st["update_checked"],
                "failed": st["update_failed"],
                "latest": st["update_latest"],
                "mode": st["update_mode"],
                "patch_id": st["update_patch_id"],
                "patch_available": st["update_patch_available"],
                "patch_notes": st["update_patch_notes"],
                "app_notes": st["update_app_notes"],
                "force_title": st["update_force_title"],
                "force_message": st["update_force_message"],
                "stage": st["update_stage"],
                "pct": st["update_pct"],
                "error": st["update_error"],
                "can_self_update": can_self,
                "self_update_note": self_note,
                "release_url": st["update_release_url"],
            },
            "vault": str(s.vault),
            "settings": s.view(),
        })

    # ---------------- 界面发来的命令 ----------------
    def execute(self, name: str, args: dict[str, Any]) -> None:
        """执行一条命令。命令名与参数以 tests/contract/commands.json 为准。"""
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
        if self.state["update_mode"] == "force":
            return
        self.recorder.muted = False

    def _do_speaker_gate(self, on: bool) -> None:
        self._change(speaker_gate=bool(on))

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

    # ---------------- 热更新、强更版本管理与应用内整包更新 ----------------
    def _apply_policy(self, policy: dict[str, Any], *, mark_checked: bool) -> None:
        self._policy = policy
        hp = policy.get("hot_patch") if isinstance(policy.get("hot_patch"), dict) else None
        active_id = hot_patch.active_patch_id()
        rolled_id = hot_patch.rolled_back_patch_id(data_root=self.data)
        mode = str(policy.get("mode") or "none")
        if hp and str(hp.get("id") or "") in {p for p in (active_id, rolled_id) if p}:
            hp = None
            if mode == "hot_patch":
                mode = "none"
        force_title = str(policy.get("force_title") or "")
        force_message = str(policy.get("force_message") or "")
        if self._schema_blocked:
            mode = "force"
            force_title = f"本机数据架构高于 v{VERSION}"
            force_message = self._schema_err
        self.state.update(
            update_checking=False,
            update_checked=mark_checked or self.state["update_checked"],
            update_failed=False,
            update_latest=policy.get("latest"),
            update_mode=mode,
            update_patch_id=hot_patch.active_patch_id(),
            update_patch_available=str(hp.get("id") or "") if hp else "",
            update_patch_notes=str(hp.get("notes") or "") if hp else "",
            update_app_notes=str(policy.get("app_notes") or ""),
            update_force_title=force_title,
            update_force_message=force_message,
            update_release_url=str(policy.get("release_url") or self.state["update_release_url"]),
        )
        if mode == "force":
            self.recorder.muted = True

    def _launch_policy_check(self, *, silent: bool) -> None:
        if self.state["update_checking"]:
            return
        self._last_policy_check = time.monotonic()
        if not silent:
            self.state["update_checking"] = True
            self.state["update_error"] = ""
        threading.Thread(target=self._check_update, args=(silent,), daemon=True, name="update-check").start()

    def _do_check_update(self) -> None:
        """查有没有新版或热补丁。启动时静默查一次策略，用户在「关于」页点检查时再主动查。"""
        self._launch_policy_check(silent=False)

    def _check_update(self, silent: bool = False) -> None:
        policy, _err = release_policy.check_policy(
            VERSION,
            installed_patch=hot_patch.active_patch_id(),
            rolled_back_patch=hot_patch.rolled_back_patch_id(data_root=self.data),
            data_root=self.data,
            allow_github_fallback=not silent,
        )
        if policy is not None:
            self._apply_policy(policy, mark_checked=True)
            return
        if silent:
            self.state["update_checking"] = False
            return
        self.state.update(
            update_checking=False,
            update_checked=True,
            update_failed=True,
            update_latest=self.state["update_latest"] if self.state["update_mode"] == "force" else None,
        )

    def _update_busy(self) -> bool:
        return self.state["update_stage"] in ("downloading", "verifying", "restarting_engine", "ready_to_relaunch")

    def _do_apply_hot_patch(self) -> None:
        with self._update_lock:
            if self._update_busy():
                return
            hp = self._policy.get("hot_patch") if isinstance(self._policy.get("hot_patch"), dict) else None
            if not hp:
                self.state.update(update_stage="error", update_error="当前没有可安装的热补丁，请先检查更新")
                return
            self._update_cancel.clear()
            self.state.update(update_stage="downloading", update_pct=0, update_error="")
        threading.Thread(target=self._run_hot_patch, args=(dict(hp),), daemon=True, name="hot-patch").start()

    def _run_hot_patch(self, hp: dict[str, Any]) -> None:
        tmp_zip = self.data / "updates" / f"patch-{hp['id']}.zip"
        state, err = auto_update.download_with_resume(
            hp.get("urls") or [],
            tmp_zip,
            expected_sha256=str(hp.get("sha256") or ""),
            min_bytes=64,
            progress_cb=lambda f: self.state.__setitem__("update_pct", round(f * 100)),
            should_cancel=self._update_cancel.is_set,
        )
        if state == "cancelled":
            self.state.update(update_stage="idle", update_pct=0, update_error="")
            return
        if state != "ok":
            self.state.update(update_stage="error", update_error=err or "热补丁下载失败")
            return
        self.state.update(update_stage="verifying", update_pct=100)
        ok, reason = hot_patch.stage_patch(
            str(hp["id"]),
            str(hp["target_app"]),
            tmp_zip,
            str(hp["sha256"]),
            str(hp["sig"]),
            key_id=str(hp.get("key_id") or "v1"),
            data_root=self.data,
        )
        with contextlib.suppress(OSError):
            tmp_zip.unlink()
        if not ok:
            self.state.update(update_stage="error", update_error=reason)
            return
        self.state.update(update_stage="restarting_engine", update_pct=100, update_error="")
        self.publish()
        self.restart_requested = True

    def _do_apply_app_update(self) -> None:
        with self._update_lock:
            if self._update_busy():
                return
            target = self.state.get("update_latest")
            if not target:
                self.state.update(update_stage="error", update_error="当前没有可安装的新版本，请先检查更新")
                return
            installed = auto_update.current_app_bundle()
            can_ok, reason = auto_update.can_self_update(installed)
            if not can_ok or not installed:
                self.state.update(update_stage="error", update_error=reason)
                return
            dmg_urls = list(self._policy.get("dmg_urls") or [])
            if not dmg_urls:
                dmg_urls = [auto_update.asset_url(str(target), "mac")]
            dmg_sha = str(self._policy.get("dmg_sha256") or "")
            self._update_cancel.clear()
            self.state.update(update_stage="downloading", update_pct=0, update_error="")
        threading.Thread(
            target=self._run_app_update,
            args=(str(target), installed, dmg_urls, dmg_sha),
            daemon=True,
            name="app-update",
        ).start()

    def _run_app_update(self, target: str, installed: str, dmg_urls: list[str], dmg_sha: str) -> None:
        override = os.environ.get("VOICELOG_FAKE_DMG", "").strip()
        urls = [override] if override else dmg_urls
        dmg = self.data / "updates" / f"VoiceLog-{target}.dmg"
        state, err = auto_update.download_with_resume(
            urls,
            dmg,
            expected_sha256="" if override else dmg_sha,
            min_bytes=1 << 20 if not override else 16,
            progress_cb=lambda f: self.state.__setitem__("update_pct", round(f * 100)),
            should_cancel=self._update_cancel.is_set,
        )
        if state == "cancelled":
            self.state.update(update_stage="idle", update_pct=0, update_error="")
            return
        if state != "ok":
            self.state.update(update_stage="error", update_error=err or "安装包下载失败")
            return
        self.state.update(update_stage="verifying", update_pct=100)
        watch_pid = int(os.environ.get("VOICELOG_PARENT_PID") or 0) or os.getpid()
        applied, msg = auto_update.apply_macos(
            str(dmg),
            installed,
            watch_pid,
            extra_wait_pid=os.getpid(),
            cleanup_dmg=True,
        )
        if not applied:
            self.state.update(update_stage="error", update_error=msg)
            return
        self.state.update(update_stage="ready_to_relaunch", update_pct=100, update_error="")
        self.publish()

    def _do_cancel_update(self) -> None:
        self._update_cancel.set()
