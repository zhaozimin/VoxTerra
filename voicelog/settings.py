#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 config_store 的读写、day_note 的 DEFAULT_VAULT、speaker 的 DEFAULT_PROFILE、storage 的 volume_ready、
         text_polish 的 clean_rules / clean_terms、i18n 的语言开关
[OUTPUT]: 对外提供 Params、Settings、parse_keywords / format_keywords
[POS]: 实时引擎正在使用的设置，即 config.yaml 在内存里的那一份。界面的改动先在这里生效再写回文件；
       有人直接改了文件，refresh 会读进来，内存与文件始终一致。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import datetime as dt
import logging
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import config_store
import i18n
from day_note import DEFAULT_VAULT
from speaker import DEFAULT_PROFILE
from storage import volume_ready
from text_polish import clean_rules, clean_terms

log = logging.getLogger("voicelog")

_TIMEZONES = ["", "Asia/Shanghai", "Asia/Tokyo", "Asia/Singapore",
              "Europe/London", "America/New_York", "America/Los_Angeles"]


@dataclass(frozen=True)
class Params:
    """设置页「参数设置」里的几个滑块。字段名就是配置项的名字。"""
    vad_threshold: float = 0.6              # 多像人声才开始记一句
    min_speech_ms: int = 300                # 短于此当作噪声
    min_silence_ms: int = 700               # 停顿多久算说完一句
    min_rms_dbfs: float = -45.0             # 响度低于此当作远处的外放
    speaker_threshold: float = 0.35         # 与本人声纹的相似度低于此当作旁人
    speaker_min_verify_sec: float = 1.2     # 短于此的句子不验声纹，太短验不准
    max_utterance_sec: float = 30.0         # 一口气说得比这更久就切开

    @classmethod
    def read(cls, cfg: dict[str, Any]) -> Params:
        return cls(**{f.name: config_store.number(cfg, f.name, f.default, type(f.default)) for f in fields(cls)})


# ---------------- 关键词窗口的文字 ↔ (纠错表, 词库) ----------------
def format_keywords(rules: dict[str, str], terms: list[str]) -> str:
    return "\n".join([f"{wrong} = {right}" for wrong, right in rules.items()] + terms)


def parse_keywords(text: str) -> tuple[dict[str, str], list[str]]:
    """每行一条：「错词 = 正词」进纠错表，单独一个词进词库；空行与 # 开头的行不算。"""
    rules: dict[str, str] = {}
    terms: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        wrong, equals, right = line.replace("＝", "=", 1).partition("=")
        if not equals:
            terms.append(line)
        elif wrong.strip():
            rules[wrong.strip()] = right.strip()
    return rules, clean_terms(terms)


class Settings:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.problem = ""           # 配置文件读不懂、写不进时的说明，界面要让用户看到
        cfg, self.problem = config_store.load(self.path)
        self._stamp = self._seen = self._read_stamp()
        self._adopt(cfg)

    # ---------------- 配置 → 正在使用的值 ----------------
    def _adopt(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.params = Params.read(cfg)
        self.vault = Path(os.path.expanduser(str(cfg.get("vault_path") or DEFAULT_VAULT)))
        self.fallback = Path(os.path.expanduser(str(cfg.get("fallback_path") or "~/voicelog-fallback")))
        self.input_device = cfg.get("input_device")
        self.stall_sec = config_store.number(cfg, "no_audio_timeout_sec", 5)
        self.energy_gate = bool(cfg.get("energy_gate", True))
        self.speaker_gate = bool(cfg.get("speaker_gate", False))
        self.speaker_profile = str(cfg.get("speaker_profile") or DEFAULT_PROFILE)
        self.prompt = str(cfg.get("initial_prompt") or "")
        self.rules, self.terms = clean_rules(cfg.get("replace")), clean_terms(cfg.get("terms"))
        self.drop_phrases = clean_terms(cfg.get("drop_phrases"))
        self.enroll_script, self.enroll_intro = cfg.get("enroll_script") or "", cfg.get("enroll_intro") or ""
        self.enroll_voiced_sec = config_store.number(cfg, "enroll_voiced_sec", 20)
        self.enroll_max_sec = config_store.number(cfg, "enroll_max_sec", 120)
        self.enroll_floor_dbfs = config_store.number(cfg, "enroll_voice_floor_dbfs", -40)
        self.enroll_quality_ok = config_store.number(cfg, "enroll_quality_ok", 0.6)
        self.timezone_choices = [str(z or "") for z in cfg.get("timezone_choices") or _TIMEZONES]
        self.timezone, self._zone = self._zone_of(str(cfg.get("timezone") or ""))
        self.ui_language = str(cfg.get("ui_language") or "")
        self.primary_language = str(cfg.get("primary_language") or "")
        self.secondary_language = str(cfg.get("secondary_language") or "")
        i18n.set_language(self.ui_language)
        i18n.set_primary(self.primary_language)
        i18n.set_secondary(self.secondary_language)

    @staticmethod
    def _zone_of(name: str) -> tuple[str, ZoneInfo | None]:
        """空名字 = 跟随系统：人飞到哪，就记哪里的时间。"""
        try:
            return name, ZoneInfo(name) if name else None
        except Exception:                       # 名字写错时 zoneinfo 会抛好几种异常
            log.error("无效时区 %r，改用系统时区", name)
            return "", None

    def at(self, epoch: float) -> dt.datetime:
        """某个时刻在日志所用时区里是几点，决定这句话写进哪一天。"""
        return dt.datetime.fromtimestamp(epoch, self._zone)

    def now(self) -> dt.datetime:
        return dt.datetime.now(self._zone)

    # ---------------- 改动 ----------------
    def change(self, **values: Any) -> None:
        """改几项设置：立即生效，再写回文件。写不进文件时照样生效，并留下说明。"""
        self._adopt({**self.cfg, **values})
        try:
            config_store.save(self.path, values)
            self.problem = ""
        except (config_store.ConfigError, OSError) as e:
            log.exception("设置没能写进配置文件")
            self.problem = f"设置已生效，但没能存进配置文件：{e}"
        self._stamp = self._seen = self._read_stamp()

    def set_vault(self, path: str) -> bool:
        """换保存位置。所在磁盘没接上、或建不了文件夹时保持原样并返回 False。"""
        vault = Path(os.path.expanduser(path))
        try:
            if not volume_ready(vault):
                raise OSError("磁盘未连接")
            vault.mkdir(parents=True, exist_ok=True)
        except OSError:
            log.exception("换保存位置失败")
            return False
        self.change(vault_path=path)
        return True

    def refresh(self) -> bool:
        """配置文件被别人改过就读进来，返回是否有新内容。隔几秒调用一次：连续两次看到同一个版本才读，
        免得读到编辑器写了一半的文件；文件不见了、或内容写坏了，继续用现在的设置。"""
        stamp, seen = self._read_stamp(), self._seen
        self._seen = stamp
        if stamp in (self._stamp, (0, 0)) or stamp != seen:
            return False
        self._stamp = stamp
        cfg, self.problem = config_store.load(self.path)
        if self.problem or cfg == self.cfg:
            return False
        self._adopt(cfg)
        return True

    def _read_stamp(self) -> tuple[int, int]:
        try:
            info = self.path.stat()
        except OSError:
            return 0, 0
        return info.st_mtime_ns, info.st_size

    def view(self) -> dict[str, Any]:
        """设置页要回显的内容。"""
        return {
            "ui_language": self.ui_language,
            "primary_language": self.primary_language,
            "secondary_language": self.secondary_language,
            "timezone": self.timezone,
            "keywords": format_keywords(self.rules, self.terms),
            **asdict(self.params),
        }
