#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 engine 的 Engine；菜单栏形态依赖 menubar_shell；离线子命令依赖 batch_worker。三者都在选定形态后才加载
[OUTPUT]: 可执行入口；对外提供 HeadlessApp
[POS]: 言壤引擎的唯一入口，PyInstaller 与 launchd 都从这里启动，按参数与环境变量选形态：
       --batch-worker <子命令>        离线转写子进程，做完即退出
       VOICELOG_HEADLESS=1            没有界面的实时引擎，由 SwiftUI 应用拉起并看管
       其余                           菜单栏应用
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import multiprocessing
import os
import platform
import signal
import subprocess
import sys
import time

if __name__ == "__main__":
    # 打包后，多进程库会用同一个可执行文件再起子进程。必须在加载任何模型库之前拦下，
    # 否则每个子进程都会把整台引擎再跑一遍。
    multiprocessing.freeze_support()

    if len(sys.argv) >= 2 and sys.argv[1] == "--batch-worker":
        import batch_worker

        sys.exit(batch_worker.main(sys.argv[2:]))

    if sys.platform == "darwin" and platform.machine() != "arm64":      # mlx 在 Intel 上一加载就崩，提前说清楚
        subprocess.run(["osascript", "-e",
                        'display dialog "言壤需要 Apple 芯片（M 系列）的 Mac。\n\n当前为 Intel 机型，暂不支持。"'
                        ' buttons {"好"} default button "好" with icon caution with title "言壤"'], check=False)
        sys.exit(1)

os.environ.setdefault("HF_HUB_DISABLE_XET", "1")        # hf_xet 在国内网络下会一直卡住

from engine import DATA, Engine, log, setup_log  # noqa: E402
from storage import data_dir, file_lock  # noqa: E402

ALREADY_RUNNING = 3             # 退出码：已有另一台引擎在记录，看管方不必重试拉起
_TAKEOVER_SEC = 30.0            # 上一台正在收尾时最多等这么久；它收尾不超过 _FLUSH_SEC
_FLUSH_SEC = 20.0
_STATE_SEC = 2.0
_COMMAND_SEC = 0.5


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def _keep_awake() -> object | None:
    """声明「正在工作」，免得系统在闲置时压低本进程的优先级并换出内存。整机照常休眠。返回值要一直持有。"""
    try:
        from Foundation import NSProcessInfo

        user_initiated_allowing_sleep = 0x00EFFFFF
        return NSProcessInfo.processInfo().beginActivityWithOptions_reason_(
            user_initiated_allowing_sleep, "VoiceLog 常驻语音采集")
    except Exception:
        log.exception("没能声明常驻活动")
        return None


class HeadlessApp:
    """没有界面的外壳：每半秒取一次命令，每两秒写一次状态。收到退出信号、或拉起它的应用不在了，就收尾退出。"""

    def __init__(self) -> None:
        self._asked_to_quit = False
        self._parent = int(os.environ.get("VOICELOG_PARENT_PID") or 0)
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, self._on_signal)

    def _on_signal(self, *_: object) -> None:
        self._asked_to_quit = True              # 只改一个值：信号可能在主线程持锁时到来，在这里拿锁会死锁

    @property
    def _leaving(self) -> bool:
        return self._asked_to_quit or bool(self._parent and os.getppid() != self._parent)

    def run(self) -> int:
        """同一个数据目录只允许一台引擎在记录，否则每句话都会写两遍。"""
        deadline = time.monotonic() + _TAKEOVER_SEC
        while not self._leaving:
            with file_lock(data_dir() / "engine.lock", timeout=1.0) as mine:
                if mine:
                    self._serve()
                    return 0
            if time.monotonic() > deadline:
                log.error("已有另一台引擎在运行，本次不启动")
                return ALREADY_RUNNING
        return 0

    def _serve(self) -> None:
        engine = Engine()
        engine.recorder.muted = _truthy("VOICELOG_START_MUTED")
        awake = _keep_awake()
        engine.start()
        published, trouble = 0.0, ""
        while not self._leaving:
            try:
                commands = engine.bridge.take()
                for name, args in commands:
                    engine.execute(name, args)
                if commands or time.monotonic() - published >= _STATE_SEC:
                    published = time.monotonic()
                    engine.refresh()
                    engine.publish()
                trouble = ""
            except Exception as e:              # 比如磁盘满了写不出状态：录音照常，同样的原因只记一次
                if str(e) != trouble:
                    log.exception("状态没能写出")
                trouble = str(e)
            time.sleep(_COMMAND_SEC)
        engine.stop(_FLUSH_SEC)
        del awake


def main() -> int:
    setup_log(DATA / "logs")
    if _truthy("VOICELOG_HEADLESS"):
        return HeadlessApp().run()
    with file_lock(data_dir() / "engine.lock", timeout=_TAKEOVER_SEC) as mine:
        if not mine:
            log.error("已有另一台引擎在运行，本次不启动")
            return ALREADY_RUNNING
        from menubar_shell import VoiceLogApp

        VoiceLogApp().run()
    return 0


if __name__ == "__main__":
    code = main()
    os._exit(code)              # 识别库的后台线程可能还在跑，走正常退出会在清理阶段崩溃
