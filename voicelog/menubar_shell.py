#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 rumps / AppKit；依赖 engine 的 Engine 执行一切动作；窗口来自 enroll_ui / replace_ui / settings_ui / main_window；
         新版安装交给 auto_update
[OUTPUT]: 对外提供 VoiceLogApp
[POS]: 菜单栏外壳：把 Engine 的状态画成菜单，把点击变成 Engine 的命令。VOICELOG_FLAVOR=full 或 app_flavor: full 时
       另开 Dock 主窗口。与 SwiftUI 界面二选一，由 voicelog_menubar.py 决定用哪个。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
import threading
import webbrowser
from dataclasses import asdict
from pathlib import Path

import rumps

import auto_update
import i18n
import update_check
from day_note import note_title
from engine import DATA, RESOURCES, VERSION, Engine
from model_fetch import MAC_MODEL_URL, model_hint, model_ready, model_status_key
from settings import format_keywords
from settings_ui import SettingsWindow
from storage import atomic_write_text

log = logging.getLogger("voicelog")

ICON_PATH = RESOURCES / "assets" / "menubar.png"    # 菜单栏模板图
ONBOARD_FLAG = DATA / ".onboarded"                  # 看过欢迎页就有这个文件


def choose_folder() -> str | None:
    """弹原生「选择文件夹」对话框，返回所选目录；取消或失败返回 None。"""
    script = 'POSIX path of (choose folder with prompt "选择语音日志保存文件夹")'
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        log.exception("选择文件夹的对话框没能打开")
        return None
    return r.stdout.strip() or None


# ---------------- 菜单栏 ----------------
class VoiceLogApp(rumps.App):
    def __init__(self):
        super().__init__("", quit_button=None)   # 标题留空，用自定义图标
        self.engine = Engine()
        self.rec, self.state = self.engine.recorder, self.engine.state
        self._has_icon = False
        self._setup_icon()
        self._show_welcome = not ONBOARD_FLAG.exists()       # 首启:tick 弹一次欢迎/告知
        self._mic_alerted = False
        self._sink_seen = "vault"
        self._model_result_seen = None
        self._update_wanted = False                          # 点了「检查更新」、正等结果
        self.engine.start()
        self._enroll_win = None      # 注册会话三件套：窗口 / 进度定时器 / 结果展示倒数
        self._enroll_timer = None
        self._enroll_close_in = 0
        settings = self.engine.settings
        full = (os.environ.get("VOICELOG_FLAVOR") or str(settings.cfg.get("app_flavor") or "lite")).strip().lower() == "full"

        self.count_item = rumps.MenuItem(i18n.t("count", n=0))  # 存引用，标题会变
        self.toggle_item = rumps.MenuItem(i18n.t("pause"), callback=self.toggle)
        codes = list(i18n.LANG_ORDER)                        # ["", zh, en, ja]
        self.ui_lang_menu, self._ui_lang_items = self._lang_menu(
            i18n.t("lang_menu", name=self._disp(settings.ui_language)),
            settings.ui_language, codes, i18n.t("follow_system"), self.pick_lang)
        self.primary_menu, self._primary_items = self._lang_menu(
            i18n.t("primary_menu", name=self._disp(settings.primary_language)),
            settings.primary_language, codes, i18n.t("follow_system"), self.pick_primary)
        self.secondary_menu, self._secondary_items = self._lang_menu(
            i18n.t("secondary_menu", name=self._disp_sec(settings.secondary_language)),
            settings.secondary_language, codes, i18n.t("none"), self.pick_secondary)
        self.tz_menu = self._build_tz_menu()                # 「时区」子菜单
        self.vault_item = rumps.MenuItem(self._vault_title(), callback=self.pick_vault)
        self.enroll_item = rumps.MenuItem(self._enroll_title(), callback=self.do_enroll)
        self.spk_item = rumps.MenuItem(self._spk_title(), callback=self.toggle_speaker)
        self.kw_item = rumps.MenuItem(i18n.t("keywords"), callback=self.do_replace)
        self.note_item = rumps.MenuItem(i18n.t("open_note"), callback=self.open_note)
        self.settings_item = rumps.MenuItem(i18n.t("settings_menu"), callback=self.do_settings)  # 滑块调参 GUI
        self.config_item = rumps.MenuItem(i18n.t("open_config"), callback=self.open_config)  # 高级:整份 config
        self.model_item = rumps.MenuItem(self._model_title(), callback=self.do_model)
        self.quit_item = rumps.MenuItem(i18n.t("quit"), callback=self.quit_app)
        self.version_item = rumps.MenuItem(i18n.t("cur_version", app=i18n.t("app_name"), v=VERSION))  # 无回调=不可点
        self.update_item = rumps.MenuItem(i18n.t("about_check_btn"), callback=self.do_update)  # 更新提示/自动更新
        self.ad_item = rumps.MenuItem("作者主页：zhaozimin.cn", callback=self.open_homepage)
        self._style_ad(self.ad_item, "📣 作者主页：zhaozimin.cn", (0.39, 0.58, 0.86))      # 柔和蓝
        self.ad2_item = rumps.MenuItem("Obsidian 资料库：guangtou.me", callback=self.open_vault_site)
        self._style_ad(self.ad2_item, "🪨 Obsidian 资料库：guangtou.me", (0.62, 0.47, 0.82))  # 柔和紫·黑曜石
        self.ad3_item = rumps.MenuItem("GitHub：github.com/zhaozimin", callback=self.open_github)
        self._style_ad(self.ad3_item, "🐱 GitHub：github.com/zhaozimin", (0.90, 0.70, 0.20))  # 柔和黄·Octocat 小猫
        self.main_win = None  # full 形态下的 Dock 主窗口(下方构建)；lite 恒为 None
        self.open_item = rumps.MenuItem(i18n.t("win_open"), callback=self.open_main) if full else None
        self.menu = ([self.open_item, None] if full else []) + [
            self.count_item,
            self.toggle_item,
            None,  # 分隔线
            self.model_item,   # 模型状态常显：🟢已就绪 / ⬇下载 / ⏳下载中 / ⚠️未找到——任何模式都不黑盒
            self.enroll_item,
            self.spk_item,
            None,  # 分隔线
            self.ui_lang_menu,
            self.primary_menu,
            self.secondary_menu,
            self.tz_menu,
            self.vault_item,
            self.kw_item,
            self.note_item,
            self.settings_item,
            self.config_item,
            None,  # 分隔线
            self.version_item,                       # 版本
            self.update_item,                        # 更新提示（检查中/已最新/有新版）
            self.ad_item,                            # 作者主页（柔和蓝）
            self.ad2_item,                           # Obsidian 资料库（柔和绿）
            self.ad3_item,                           # GitHub（柔和黄）
            self.quit_item,
        ]

        # full 形态：常驻 Dock + 构建主窗口(首页/历史/设置/关于)，与菜单栏并存
        if full:
            import ui_common
            ui_common.floor_regular()
            try:
                from main_window import MainWindow
                self.main_win = MainWindow(self)
            except Exception:
                log.exception("主窗口没能打开")

    def open_main(self, _=None):
        if self.main_win is not None:
            self.main_win.show()

    def _setup_icon(self):
        """用 logo 模板图当菜单栏图标(替代 emoji)。rumps 把图标写死 20×20 方形会压扁宽 logo，
        故建好后用 PyObjC 按真实像素宽高比重设尺寸(高约 19pt)。失败则退回 emoji。"""
        try:
            if not ICON_PATH.exists():
                return
            self._template = True               # 模板模式：深/浅菜单栏自动反色
            self.icon = str(ICON_PATH)          # rumps 建 _icon_nsimage(默认 20×20)
            img = self._icon_nsimage
            reps = img.representations() if img is not None else None
            if reps:
                asp = reps[0].pixelsWide() / max(1, reps[0].pixelsHigh())
                img.setSize_((round(19 * asp), 19))   # 保宽高比
            self._has_icon = True
        except Exception:
            log.exception("菜单栏图标没能加载")

    def _vault_title(self) -> str:
        vault = self.engine.settings.vault
        return i18n.t("vault", p="/".join(vault.parts[-2:]))

    def pick_vault(self, _):
        p = choose_folder()
        if p:
            self.engine.execute("set_vault", {"path": p})
            self.vault_item.title = self._vault_title()

    # ---------------- 声纹：注册 + 门控开关 ----------------
    def _enroll_title(self) -> str:
        if self.state.get("enrolling"):
            return i18n.t("enroll_running")
        if self.state.get("enrolled"):
            return "🟢 " + i18n.t("enroll_item", mark=i18n.t("mark_done"))   # 已注册=绿圈
        return i18n.t("enroll_item", mark=i18n.t("mark_todo"))

    def do_enroll(self, _):
        if self.state.get("enrolling") or getattr(self, "_enroll_win", None):
            return  # 已在注册中 / 窗口已开 → 不重复弹
        if not self.rec.speaker.available():
            rumps.alert(i18n.t("spk_unavail_t"), i18n.t("spk_unavail_b"))
            return
        intro = self.engine.settings.enroll_intro or i18n.enroll_intro()
        script = self.engine.settings.enroll_script or i18n.enroll_script()
        try:                               # 第一阶段：弹「须知页」，不录音；点开始才进采集
            from enroll_ui import EnrollWindow
            self._enroll_win = EnrollWindow(intro, script,
                                            on_start=self._enroll_start,
                                            on_cancel=self._enroll_cancel)
        except Exception:
            log.exception("注册窗口没能打开")
            self._enroll_win = None
            if rumps.alert(i18n.t("enroll_fail_t"), i18n.t("enroll_fail_b"),
                           ok=i18n.t("open_logs"), cancel=i18n.t("close")) == 1:
                self.open_logs()

    def _enroll_start(self):
        """用户点「开始」后才真正录音 + 启动进度刷新定时器。"""
        if self._enroll_timer:           # 先停掉残留定时器，避免孤儿计时器叠加
            self._enroll_timer.stop()
        self._enroll_close_in = 12
        self.rec.enroll()
        self._enroll_timer = rumps.Timer(self._enroll_tick, 0.25)
        self._enroll_timer.start()

    def _enroll_cancel(self):
        """用户点「取消」：停采集与定时器、清引用（窗口自身随后关闭）。"""
        self.rec.cancel_enroll()
        t = getattr(self, "_enroll_timer", None)
        if t:
            t.stop()
        self._enroll_timer = None
        self._enroll_win = None

    def _enroll_tick(self, _):
        st = self.state
        win = getattr(self, "_enroll_win", None)
        if win is None:                # 已取消/收尾 → 停定时器
            t = getattr(self, "_enroll_timer", None)
            if t:
                t.stop()
            return
        if st.get("enrolling"):        # 采集中：刷进度
            win.update(st.get("enroll_progress", 0.0), st.get("enroll_voiced", 0.0),
                       self.engine.settings.enroll_voiced_sec, st.get("enroll_elapsed", 0))
            self._enroll_close_in = 12
            return
        if not getattr(win, "_finished", False):  # 刚结束：展示结果
            if st["enroll_result"] == "cancelled":
                win.finish(False, i18n.t("cancelled"))
            elif st["enroll_result"] == "ok":
                q = st.get("enroll_quality")
                qp = f"{round(q*100)}%" if isinstance(q, (int, float)) else "—"
                tip = "" if (not isinstance(q, (int, float)) or q >= self.engine.settings.enroll_quality_ok) else i18n.t("quality_low")
                win.finish(True, i18n.t("done", q=qp) + tip)
            else:
                win.finish(False, i18n.t("failed"))
        self._enroll_close_in -= 1
        if self._enroll_close_in <= 0:  # 结果展示 ~3s 后自动收尾
            self._enroll_win = None      # 先断引用 + 停表，再关窗——确保没有 tick 能碰到关掉的窗口
            if self._enroll_timer:
                self._enroll_timer.stop()
                self._enroll_timer = None
            win.close()

    def _spk_title(self) -> str:
        s = self.state.get("last_score")
        # 圈色：关=🔴；开且上句相似度低于阈值(识别度不高)=🟡；开且正常=🟢
        if not self.rec.speaker_on:
            dot = "🔴"
        elif s is not None and s < self.engine.settings.params.speaker_threshold:
            dot = "🟡"
        else:
            dot = "🟢"
        tail = i18n.t("spk_score", s=s) if (self.rec.speaker_on and s is not None) else ""
        state = i18n.t("on") if self.rec.speaker_on else i18n.t("off")
        return f"{dot} " + i18n.t("spk_gate", state=state) + tail

    def toggle_speaker(self, _):
        if not self.rec.speaker.enrolled and not self.rec.speaker_on:
            rumps.alert(i18n.t("need_enroll_t"), i18n.t("need_enroll_b"))
            return
        self.engine.execute("speaker_gate", {"on": not self.rec.speaker_on})
        self.spk_item.title = self._spk_title()

    # ---------------- 关键词管理（纠错 + 识别词库） ----------------
    def do_replace(self, _):
        if self.state.get("enrolling") or self._enroll_win:
            rumps.alert(i18n.t("replace_busy_t"), i18n.t("replace_busy_b"))
            return
        try:
            from replace_ui import ReplaceWindow
            s = self.engine.settings
            win = ReplaceWindow(format_keywords(s.rules, s.terms))
            result, text = win.run_modal()
        except Exception:
            log.exception("关键词窗口没能打开")
            if rumps.alert(i18n.t("kw_fail_t"), i18n.t("kw_fail_b"),
                           ok=i18n.t("open_logs"), cancel=i18n.t("close")) == 1:
                self.open_logs()
            return
        if result != "save":
            return
        self.engine.execute("save_keywords", {"text": text})
        s = self.engine.settings
        rumps.alert(i18n.t("kw_saved_t"), i18n.t("kw_saved_b", r=len(s.rules), t=len(s.terms)))

    @staticmethod
    def _tz_title(tz: str) -> str:
        return i18n.t("tz", tz=tz or i18n.t("follow_system"))

    def _build_tz_menu(self):
        cur = self.engine.settings.timezone
        menu = rumps.MenuItem(self._tz_title(cur))
        self._tz_items = {}                       # 时区码 → 菜单项(靠身份判定，不靠标题)
        for tz in self.engine.settings.timezone_choices:
            label = i18n.t("follow_system") if tz == "" else tz
            item = rumps.MenuItem(label, callback=self.pick_tz)
            item.state = 1 if tz == cur else 0
            menu.add(item)
            self._tz_items[tz] = item
        self._tz_follow = self._tz_items.get("")
        return menu

    def pick_tz(self, sender):
        tz = next((z for z, it in self._tz_items.items() if it is sender), "")
        self.engine.execute("set_timezone", {"tz": tz})
        self._check(self._tz_items, self.engine.settings.timezone)
        self.tz_menu.title = self._tz_title(self.engine.settings.timezone)

    # ---------------- 语言：界面语言 / 主语言(转写) / 辅语言(夹杂) 三者独立 ----------------
    @staticmethod
    def _disp(code):
        return i18n.lang_display(code) if code else i18n.t("follow_system")

    @staticmethod
    def _disp_sec(code):
        return i18n.lang_display(code) if code else i18n.t("none")

    def _lang_menu(self, title, cur, codes, none_label, cb):
        menu = rumps.MenuItem(title)
        items = {}
        for code in codes:
            label = none_label if code == "" else i18n.lang_display(code)
            it = rumps.MenuItem(label, callback=cb)
            it.state = 1 if code == cur else 0
            menu.add(it)
            items[code] = it
        return menu, items

    @staticmethod
    def _check(items, code):
        for c, it in items.items():
            it.state = 1 if c == code else 0

    def pick_lang(self, sender):           # 界面语言
        self._pick_language("ui", self._ui_lang_items, sender)
        self._apply_language()

    def pick_primary(self, sender):        # 主语言=转写语言(下一句即生效)
        code = self._pick_language("primary", self._primary_items, sender)
        self.primary_menu.title = i18n.t("primary_menu", name=self._disp(code))

    def pick_secondary(self, sender):      # 辅语言=日常夹杂语言
        code = self._pick_language("secondary", self._secondary_items, sender)
        self.secondary_menu.title = i18n.t("secondary_menu", name=self._disp_sec(code))

    def _pick_language(self, which, items, sender):
        code = next((c for c, it in items.items() if it is sender), "")
        self.engine.execute("set_language", {which: code})
        self._check(items, code)
        return code

    def _apply_language(self):
        """设置变了就重刷所有菜单标题(已打开的窗口下次开启时即为新语言)。"""
        s = self.engine.settings
        self.toggle_item.title = i18n.t("resume") if self.rec.muted else i18n.t("pause")
        self.vault_item.title = self._vault_title()
        self.kw_item.title = i18n.t("keywords")
        self.note_item.title = i18n.t("open_note")
        self.settings_item.title = i18n.t("settings_menu")
        self.config_item.title = i18n.t("open_config")
        self.quit_item.title = i18n.t("quit")
        self.tz_menu.title = self._tz_title(s.timezone)
        if getattr(self, "_tz_follow", None):
            self._tz_follow.title = i18n.t("follow_system")
        self.ui_lang_menu.title = i18n.t("lang_menu", name=self._disp(s.ui_language))
        self.primary_menu.title = i18n.t("primary_menu", name=self._disp(s.primary_language))
        self.secondary_menu.title = i18n.t("secondary_menu", name=self._disp_sec(s.secondary_language))
        if self._ui_lang_items.get(""):
            self._ui_lang_items[""].title = i18n.t("follow_system")
        if self._primary_items.get(""):
            self._primary_items[""].title = i18n.t("follow_system")
        if self._secondary_items.get(""):
            self._secondary_items[""].title = i18n.t("none")
        self.spk_item.title = self._spk_title()
        self.enroll_item.title = self._enroll_title()

    def _run_commands(self):
        """执行 SwiftUI 界面发来的命令。只有「注册声音」走本外壳自己的窗口。"""
        commands = self.engine.bridge.take()
        for name, args in commands:
            if name == "enroll":
                self.do_enroll(None)
            else:
                self.engine.execute(name, args)
        if commands:
            self._apply_language()

    @rumps.timer(2)
    def tick(self, _):
        self.engine.refresh()
        st, vault = self.state, self.engine.settings.vault
        if self._show_welcome:                         # 首启告知(正在聆听麦克风、音频不存盘)——只弹一次,写哨兵
            self._show_welcome = False
            rumps.alert(i18n.t("welcome_t"), i18n.t("welcome_b", v=str(vault)))
            try:
                ONBOARD_FLAG.write_text("1", encoding="utf-8")
            except OSError:
                log.exception("欢迎页标记没能写下")
        issue, _detail = self.engine.issue()
        if issue == "mic_denied" and not self._mic_alerted:   # 麦克风被拒:醒目提示 + 一键跳隐私设置
            self._mic_alerted = True
            if rumps.alert(i18n.t("mic_denied_t"), i18n.t("mic_denied_b"),
                           ok=i18n.t("mic_open_settings"), cancel=i18n.t("cancel")) == 1:
                self.open_mic_settings()
        if st["sink"] != self._sink_seen:              # 落点变了才提醒一次
            self._sink_seen = st["sink"]
            text = {"memory": "write_lost_b", "fallback": "fell_back_b"}.get(st["sink"])
            if text:
                rumps.notification(i18n.t("app_name"), "", i18n.t(text))
        on_fallback = st["sink"] != "vault"
        tag = i18n.t("backup") if on_fallback else ""
        drop = i18n.t("drop", d=st["dropped"]) if st["dropped"] else ""
        self.count_item.title = i18n.t("count", n=st["count"]) + drop + tag
        self.enroll_item.title = self._enroll_title()  # 注册状态/进度实时刷新
        self.spk_item.title = self._spk_title()        # 显示上句相似度，便于校准阈值
        self.model_item.title = self._model_title()    # 常显:任何模式都刷新模型状态(主线程)
        self._refresh_update_item()
        if st.pop("update_apply", False):              # 新版已就位 → 退出本进程,helper 接力替换+重启
            self.quit_app(None)
        ur = st.pop("update_result", None)             # 自动更新失败 → 弹窗告知
        if ur:
            rumps.alert(i18n.t("upd_fail_t"), ur)
        result = (st["model_result"], st["model_result_id"])
        if result != self._model_result_seen:
            self._model_result_seen = result
            if result[0] == "ok":
                rumps.notification(i18n.t("app_name"), "", i18n.t("model_done"))
            elif result[0] == "fail":
                rumps.alert(i18n.t("model_fail_t"), model_hint(MAC_MODEL_URL, self.engine.models.current))
        if st["model_dl"]:
            mark = "⬇"            # 正在下载模型
        elif st["enrolling"]:
            mark = "●"            # 正在注册声纹
        elif issue == "on_fallback":
            mark = "🟠"           # 外置盘掉线，正写内置备用盘
        elif issue:
            mark = "⚠️"
        else:
            mark = "⏸" if self.rec.muted else ""
        # 有图标：正常→空标题(只显 logo)，异常→状态符号；无图标→退回 emoji
        self.title = mark if self._has_icon else (mark or "🎙")

        # full 形态：首帧把主窗口端到前台(在 run 循环里 show 比 __init__ 更稳)，此后每拍刷新首页
        if self.main_win is not None:
            if not getattr(self, "_main_shown", False):
                self._main_shown = True
                self.main_win.show()
            self.main_win.refresh()

        self._run_commands()
        self.engine.publish()

    def toggle(self, sender):
        self.rec.muted = not self.rec.muted
        sender.title = i18n.t("resume") if self.rec.muted else i18n.t("pause")

    # ---------------- 语音模型：检查 / 从 GitHub 下载（国内可达，绕开 HF） ----------------
    def _model_name(self) -> str:
        """当前所用模型的友好名(目录名/HF repo 名末段)，让用户知道在用哪个模型。"""
        return Path(self.engine.models.current).name

    def _model_title(self) -> str:
        # 四态常显，让用户一眼确知本地模型状态，绝不黑盒。判定收敛在 model_status_key(可单测)。
        models = self.engine.models
        key = model_status_key(self.state["model_dl"], model_ready(models.current), models.managed)
        if key == "model_dling":
            return i18n.t(key, p=self.state["model_pct"])
        if key == "model_check":
            return i18n.t(key, m=self._model_name())     # 🟢 已就绪：<模型名>
        return i18n.t(key)

    def do_model(self, _):
        models = self.engine.models
        if model_ready(models.current):
            rumps.alert(i18n.t("app_name"), i18n.t("model_check", m=self._model_name()))   # 已就绪：确认状态
        elif models.managed:
            self.engine.execute("model_download", {"id": "turbo"})
        else:
            rumps.alert(i18n.t("model_missing_t"), i18n.t("model_missing_b"))  # 直连但路径无模型

    # ---------------- 更新：用户点了才查，查到再点才装 ----------------
    def _refresh_update_item(self):
        """更新提示常显(主线程刷新)：下载中=进度；有新版=琥珀黄；已最新=绿；没查过=「检查更新」。"""
        app, st = i18n.t("app_name"), self.state
        if st.get("updating"):
            self.update_item.title = i18n.t("upd_downloading", p=st.get("update_pct", 0))
        elif st["update_checking"]:
            self.update_item.title = i18n.t("upd_checking")
        elif st["update_latest"]:
            self._style_ad(self.update_item, i18n.t("upd_avail", app=app, v=st["update_latest"]), (0.92, 0.66, 0.15))
        elif st["update_failed"]:
            self.update_item.title = i18n.t("upd_check_fail")
        elif st["update_checked"]:
            self._style_ad(self.update_item, i18n.t("upd_latest", app=app, v=VERSION), (0.30, 0.72, 0.40))
        else:
            self.update_item.title = i18n.t("about_check_btn")

    def open_releases(self, _=None):
        webbrowser.open(update_check.RELEASES_PAGE)

    # ---------------- 自动更新：确认 → 下载 → 校验 → 覆盖 → 重启 ----------------
    def do_update(self, _):
        latest = self.state["update_latest"]
        if not latest:                       # 还没查过，或上次查到已是最新 → 现在查
            self.engine.execute("check_update", {})
            self._refresh_update_item()
            return
        if self.state.get("updating"):
            return
        installed = auto_update.app_bundle_root(sys.executable)
        if not installed:                    # 源码/开发运行,无法自更新 → 打开下载页
            rumps.alert(i18n.t("app_name"), i18n.t("upd_dev"))
            self.open_releases()
            return
        if rumps.alert(i18n.t("upd_confirm_t", v=latest),
                       i18n.t("upd_confirm_b", app=i18n.t("app_name"), v=latest),
                       ok=i18n.t("upd_ok"), cancel=i18n.t("upd_cancel")) != 1:
            return
        self.state["updating"] = True
        self.state["update_pct"] = 0
        threading.Thread(target=self._run_update, args=(latest, installed), daemon=True).start()

    def _run_update(self, latest, installed):
        """后台线程：下载新 dmg → apply_macos(挂载+校验+派 helper)。只改 state,UI 交给 tick。
        VOICELOG_FAKE_DMG=file://... 可指定本地更新包用于 QA(生产不设此变量则走 GitHub)。"""
        url = os.environ.get("VOICELOG_FAKE_DMG") or auto_update.asset_url(latest, "mac")
        dmg = Path(tempfile.gettempdir()) / f"VoiceLog-{latest}.dmg"
        ok = auto_update.download_file(
            url, dmg, lambda f: self.state.__setitem__("update_pct", round(f * 100)))
        if not ok:
            self.state["updating"] = False
            self.state["update_result"] = i18n.t("upd_dl_fail")
            return
        applied, msg = auto_update.apply_macos(str(dmg), installed, os.getpid())
        if applied:
            self.state["update_apply"] = True   # tick 退出本进程 → helper 完成替换+重启
        else:
            self.state["updating"] = False
            self.state["update_result"] = msg

    def open_note(self, _):
        note = self.engine.today_note
        try:
            if not note.exists():
                atomic_write_text(note, note_title(note.stem))
        except OSError:                      # 外置盘没接上：打开正在写的备用笔记
            note = self.engine.settings.fallback / note.name
        subprocess.run(["open", str(note)], check=False)

    def open_config(self, _=None):
        self.engine.execute("open_config", {})

    def do_settings(self, _):
        """滑块参数设置窗口：保存即写回 config.yaml 并即时生效。"""
        if getattr(self, "_settings_open", False):
            return
        cur = asdict(self.engine.settings.params)
        self._settings_open = True
        try:
            result, vals = SettingsWindow(cur).run_modal()
        except Exception:
            log.exception("参数窗口没能打开")
            result, vals = "cancel", {}
        finally:
            self._settings_open = False
        if result == "save" and vals:
            self.engine.execute("set_params", vals)
            rumps.notification(i18n.t("app_name"), i18n.t("settings_saved_t"), i18n.t("settings_saved_b"))

    def open_logs(self, _=None):
        subprocess.run(["open", str(DATA / "logs")], check=False)   # 出错弹窗里的「打开日志」按钮

    def open_mic_settings(self):
        subprocess.run(["open",
                        "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"])

    def open_homepage(self, _):
        webbrowser.open("https://zhaozimin.cn")

    def open_vault_site(self, _):
        # 显示名仍写 guangtou.me,但直达飞书资料库(免费引流)
        webbrowser.open("https://my.feishu.cn/wiki/VzguwklrZi272ukWRCccp6kMnre")

    def open_github(self, _):
        webbrowser.open("https://github.com/zhaozimin")   # GitHub 主页(分享其他工具)

    def _style_ad(self, item, text, rgb):
        """把广告位做成柔和彩色粗体文字（只染文字色，不加背景）。rgb=(r,g,b) 各 0~1。"""
        try:
            from AppKit import (NSAttributedString, NSColor, NSFont,
                                NSForegroundColorAttributeName, NSFontAttributeName)
            attrs = {
                NSForegroundColorAttributeName:
                    NSColor.colorWithSRGBRed_green_blue_alpha_(rgb[0], rgb[1], rgb[2], 1.0),
                NSFontAttributeName: NSFont.boldSystemFontOfSize_(13),
            }
            item._menuitem.setAttributedTitle_(
                NSAttributedString.alloc().initWithString_attributes_(text, attrs))
        except Exception:
            log.exception("菜单项没能上色")

    def quit_app(self, _):
        self.engine.stop(10)                 # 已经说出口的先写完再走
        rumps.quit_application()
