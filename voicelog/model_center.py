#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 asr 的模型定位、model_fetch 的下载器与档位表、transcribe_sensevoice 的下载入口；选中的模型记在 settings 里
[OUTPUT]: 对外提供 ModelCenter
[POS]: 识别模型的下载、切换、删除，实时引擎的两种外壳共用。进度与结果写进 state，由界面读取；
       下载在后台线程，一次只下一个。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import logging
import shutil
import threading
from pathlib import Path
from typing import Any

import asr
import transcribe_sensevoice
from model_fetch import MODEL_IDS, download_model, get_model_url, model_ready, part_of
from settings import Settings

log = logging.getLogger("voicelog")


class ModelCenter:
    def __init__(self, root: Path, settings: Settings, state: dict[str, Any]):
        self._root = root
        self._settings = settings
        self._state = state
        self._turn = 0                          # 第几次下载；取消后立刻重下时，旧线程据此知道自己已经作废
        self._reached: dict[str, int] = {}      # 各档上次下到百分之几，续传时从这里接着显示
        state.update(model_dl=False, model_dl_id=None, model_pct=0, model_result=None, model_result_id=None)

    @property
    def downloaded(self) -> list[str]:
        """已经在本机、可以直接用的各档，含安装包自带的。"""
        roots = (self._root, asr.bundled_models())
        return [m for m in MODEL_IDS if any(model_ready(asr.model_dir(r, m)) for r in roots)]

    # ---------------- 正在用的模型 ----------------
    @property
    def current(self) -> str:
        """正在用的模型在哪：本地目录，或识别库能自己去取的仓库名。"""
        return asr.resolve_model(self._settings.cfg, self._root, asr.bundled_models())

    @property
    def current_id(self) -> str:
        """正在用的是哪一档；配置里写了别的模型时为空。"""
        name = Path(self.current).name
        return next((m for m in MODEL_IDS if asr.model_dir(self._root, m).name == name), "")

    @property
    def managed(self) -> bool:
        """配置写的是 auto：缺模型时由言壤自己下载。"""
        cfg = self._settings.cfg
        return str(cfg.get("asr_model") or cfg.get("model") or asr.MANAGED).strip().lower() == asr.MANAGED

    def use(self, model_id: str) -> bool:
        """换到已下载好的某一档，下一句话就用它。"""
        folder = asr.model_dir(self._root, model_id)
        if model_id not in MODEL_IDS or not model_ready(folder):
            return False
        # model 是早期版本的配置项，只认 Whisper；保持同步，换回旧版本时仍能用
        self._settings.change(asr_model=str(folder), **({} if model_id == "sensevoice" else {"model": str(folder)}))
        return True

    # ---------------- 下载 ----------------
    def _leftovers(self, model_id: str) -> list[Path]:
        """这一档没下完时留在磁盘上的文件。"""
        folder = asr.model_dir(self._root, model_id)
        if model_id != "sensevoice":
            return [part_of(folder)]
        archive = transcribe_sensevoice.archive_path(folder)
        return [archive.with_name(archive.name + ".part"), archive]

    def download(self, model_id: str) -> None:
        """后台下载某一档。断了自动续；已下好、或正在下别的时不做事。"""
        folder = asr.model_dir(self._root, model_id)
        if model_id not in MODEL_IDS or self._state["model_dl"] or model_ready(folder):
            return
        self._turn += 1
        resumed = any(p.exists() for p in self._leftovers(model_id))
        self._state.update(model_dl=True, model_dl_id=model_id, model_result=None, model_result_id=None,
                           model_pct=self._reached.get(model_id, 0) if resumed else 0)
        threading.Thread(target=self._fetch, args=(self._turn, model_id, folder), daemon=True).start()

    def cancel(self) -> None:
        """停止下载，已下的部分留着，下次接着下。"""
        if self._state["model_dl"]:
            model_id = self._state["model_dl_id"]
            self._turn += 1
            self._state.update(model_dl=False, model_dl_id=None, model_result="cancelled", model_result_id=model_id)

    def _fetch(self, turn: int, model_id: str, folder: Path) -> None:
        def stopped() -> bool:
            return self._turn != turn

        def progress(done: float) -> None:
            if not stopped():
                self._state["model_pct"] = self._reached[model_id] = round(done * 100)

        ok = False
        try:
            if model_id == "sensevoice":
                transcribe_sensevoice.ensure_sensevoice_model(folder, progress_cb=progress, should_cancel=stopped)
                ok = True
            else:
                ok = download_model(get_model_url(model_id, "mac"), folder, progress, should_cancel=stopped)
        except Exception:
            if not stopped():
                log.exception("模型 %s 下载失败", model_id)
        if stopped():
            return
        if ok and asr.model_missing(self.current):      # 第一次用：下好哪个就用哪个，不必再点一次「使用」
            self.use(model_id)
        self._state.update(model_dl=False, model_dl_id=None, model_result="ok" if ok else "fail",
                           model_result_id=model_id)

    def delete(self, model_id: str) -> None:
        """删掉某一档和它没下完的部分。正在用的、正在下的不删。"""
        folder = asr.model_dir(self._root, model_id)
        if (model_id not in MODEL_IDS or self._state["model_dl_id"] == model_id
                or Path(self.current) == folder):
            return
        shutil.rmtree(folder, ignore_errors=True)
        for path in self._leftovers(model_id):
            path.unlink(missing_ok=True)
        self._reached.pop(model_id, None)
