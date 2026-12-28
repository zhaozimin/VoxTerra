#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 hashlib/os/sys/tempfile/subprocess/urllib/pathlib；依赖 update_check 的 REPO、model_fetch 的断点续传；
         macOS 的 codesign/spctl/hdiutil/ditto
[OUTPUT]: 对外提供 asset_url / app_bundle_root / current_app_bundle / can_self_update / download_file /
          download_with_resume / verify_macos_app / apply_macos / run_windows_installer / TEAM_ID
[POS]: 「应用内整包更新」执行层。release_policy 与 update_check 负责「要不要更」，本模块负责「权限预检→断点续传→
       SHA-256 与三关签名校验→双进程安全替换→自动重启」。任何一步失败都不破坏现有安装。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md

安全第一：覆盖前必过三关——codesign 签名完整 + spctl 公证放行 + TeamIdentifier 是我们本人。
  三关任一不过立即中止，旧版原封不动。替换用「ditto 旁拷 + 原子重命名 + 失败回滚」，断点不致砖。
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Callable, Sequence

import model_fetch
import update_check

TEAM_ID = "NNB86K8P8S"   # Developer ID Application: Zimin Zhao —— 只认本人签名的更新包
_DL_BASE = f"https://github.com/{update_check.REPO}/releases/download"
_ASSETS = {"mac": "VoiceLog-macOS.dmg", "win": "VoiceLog-Windows.exe"}      # 每个版本都用同样的文件名，官网下载按钮也指向它们


# ============================================================================
#  纯函数：下载地址拼装 / .app 根推断 / 自更新条件预检
# ============================================================================
def asset_url(version: str, plat: str) -> str:
    """版本号 → 在线安装包下载直链。mac 与 win 的安装包在同一个 release 里。"""
    return f"{_DL_BASE}/v{version.lstrip('vV')}/{_ASSETS[plat]}"


def app_bundle_root(executable: str) -> str | None:
    """从可执行路径上溯找到 .app 根；非打包(源码运行)路径里没有 .app → None。"""
    p = Path(executable)
    for cand in [p, *p.parents]:
        if cand.suffix == ".app":
            return str(cand)
    return None


def current_app_bundle() -> str | None:
    """优先取 SwiftUI 主进程传入的 VOICELOG_APP_BUNDLE，其次从 sys.executable 推断。"""
    env = os.environ.get("VOICELOG_APP_BUNDLE", "").strip()
    if env and env.endswith(".app"):
        return env
    return app_bundle_root(sys.executable)


def can_self_update(app_path: str | None) -> tuple[bool, str]:
    """检查当前安装位置能否应用内原地覆盖：排除源码运行、App Translocation、只读 DMG 卷与无写权目录。"""
    if not app_path:
        return False, "当前为源码运行模式，请手动下载更新"
    p = Path(app_path)
    try:
        resolved = str(p.resolve())
    except OSError:
        resolved = app_path
    if "/AppTranslocation/" in app_path or "/AppTranslocation/" in resolved:
        return False, "应用正从临时只读目录运行，请先将其拖进「应用程序」后再更新"
    if not p.exists():
        return False, "找不到当前应用包位置，请前往下载页手动覆盖"
    parent = p.parent
    if str(p).startswith("/Volumes/") and not os.access(parent, os.W_OK):
        return False, "应用正在只读磁盘映像中运行，请先拖进「应用程序」后再更新"
    if not (os.access(p, os.W_OK) and os.access(parent, os.W_OK)):
        return False, "安装目录没有写入权限，请前往下载页手动覆盖"
    return True, ""


def file_sha256(path: Path | str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest().lower()


# ============================================================================
#  下载：流式 + 断点续传 + 多镜像兜底 + SHA-256 校验
# ============================================================================
def download_file(url: str, dest, progress_cb=None, timeout: float = 60) -> bool:
    """兼容旧调用的单次流式下载（保留供菜单栏旧壳与单测使用）。"""
    dest = Path(dest)
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "VoiceLog"})
        with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress_cb and total:
                    progress_cb(min(1.0, done / total))
        if total and done != total:
            return False
        tmp.replace(dest)
        return True
    except Exception:
        return False
    finally:
        with contextlib.suppress(Exception):
            tmp.unlink()


def download_with_resume(
    urls: Sequence[str],
    dest: Path | str,
    *,
    expected_sha256: str = "",
    min_bytes: int = 1024,
    progress_cb: Callable[[float], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[str, str]:
    """复用 model_fetch.fetch_all 的断点续传下载；顺次尝试镜像并校验最小体积与可选 SHA-256。
    返回 ('ok'|'cancelled'|'fail', 失败原因)。"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")

    # 已有同版本已下满文件且校验通过时直接复用，不重复下载 360 MB
    if dest.is_file() and dest.stat().st_size >= min_bytes:
        if not expected_sha256 or file_sha256(dest) == expected_sha256.strip().lower():
            if progress_cb:
                progress_cb(1.0)
            return "ok", ""
        with contextlib.suppress(OSError):
            dest.unlink()

    candidates = [str(u).strip() for u in urls if str(u or "").strip()]
    if not candidates:
        return "fail", "没有可用的安装包下载地址"

    last_err = "下载未完成，进度已保留，可稍后重试"
    for idx, url in enumerate(candidates):
        if should_cancel and should_cancel():
            return "cancelled", ""
        state = model_fetch.fetch_all(url, part, progress_cb=progress_cb, should_cancel=should_cancel)
        if state == "cancelled":
            return "cancelled", ""
        if state != "ok":
            last_err = "网络中断，下载进度已保留，点更新可继续"
            continue
        if not part.is_file() or part.stat().st_size < min_bytes:
            with contextlib.suppress(OSError):
                part.unlink()
            last_err = "下载到的安装包不完整"
            continue
        if expected_sha256 and file_sha256(part) != expected_sha256.strip().lower():
            with contextlib.suppress(OSError):
                part.unlink()
            last_err = "安装包校验值不匹配（可能被篡改或损坏）"
            if idx + 1 < len(candidates):
                continue
            return "fail", last_err
        part.replace(dest)
        return "ok", ""
    return "fail", last_err


# ============================================================================
#  macOS：覆盖前三关校验（安全闸）
# ============================================================================
def verify_macos_app(app_path: str, team_id: str = TEAM_ID) -> bool:
    """三关全过才算可信：① codesign 签名结构完整 ② spctl 公证/Gatekeeper 放行 ③ TeamID 是本人。"""
    try:
        if subprocess.run(["codesign", "--verify", "--deep", "--strict", app_path],
                          capture_output=True).returncode != 0:
            return False
        if subprocess.run(["spctl", "-a", "-t", "exec", "-vv", app_path],
                          capture_output=True).returncode != 0:
            return False
        r = subprocess.run(["codesign", "-dvv", app_path], capture_output=True, text=True)
        return f"TeamIdentifier={team_id}" in (r.stdout + r.stderr)
    except Exception:
        return False


_HELPER = r"""#!/bin/bash
# 等界面与引擎双进程全部退出 → 原子替换 → 卸载 dmg → 清理缓存包 → 重启。
# 任何替换失败都回滚，绝不留下半个 App。
PID="$1"; EXTRA_PID="$2"; INSTALLED="$3"; NEW="$4"; MNT="$5"; CLEAN_DMG="$6"
wait_gone() {
  local target="$1"
  [ -n "$target" ] && [ "$target" != "0" ] || return 0
  for i in $(seq 1 120); do /bin/kill -0 "$target" 2>/dev/null || break; sleep 0.5; done
}
wait_gone "$PID"
wait_gone "$EXTRA_PID"
BAK="$INSTALLED.bak.$$"; STAGE="$INSTALLED.new.$$"
if /usr/bin/ditto "$NEW" "$STAGE"; then
  if /bin/mv "$INSTALLED" "$BAK" 2>/dev/null; then
    if /bin/mv "$STAGE" "$INSTALLED" 2>/dev/null; then
      /bin/rm -rf "$BAK"
    else
      /bin/mv "$BAK" "$INSTALLED"        # 回滚
      /bin/rm -rf "$STAGE"
    fi
  else
    /bin/rm -rf "$STAGE"                 # 旧版没动
  fi
fi
/usr/bin/hdiutil detach "$MNT" >/dev/null 2>&1
if [ -n "$CLEAN_DMG" ] && [ -f "$CLEAN_DMG" ]; then
  /bin/rm -f "$CLEAN_DMG"
fi
/usr/bin/open "$INSTALLED"
"""


def apply_macos(
    dmg_path: str,
    installed_app: str,
    pid: int,
    *,
    extra_wait_pid: int = 0,
    cleanup_dmg: bool = False,
) -> tuple[bool, str]:
    """挂载 dmg → 校验新 App → 派分离 helper(等界面与引擎进程退出后替换+重启)。
    返回 (是否已交给 helper, 失败原因)。成功后调用方应立即通知主应用退出。"""
    ok_perm, perm_reason = can_self_update(installed_app)
    if not ok_perm:
        return False, perm_reason
    out = subprocess.run(["hdiutil", "attach", "-nobrowse", "-noverify", "-noautoopen", dmg_path],
                         capture_output=True, text=True)
    if out.returncode != 0:
        return False, "挂载 dmg 失败"
    mnt = None
    for line in out.stdout.splitlines():
        cols = line.split("\t")
        if cols and cols[-1].strip().startswith("/Volumes/"):
            mnt = cols[-1].strip()
    if not mnt:
        return False, "找不到挂载点"
    try:
        apps = list(Path(mnt).glob("*.app"))
        if not apps:
            subprocess.run(["hdiutil", "detach", mnt], capture_output=True)
            return False, "dmg 内没有 .app"
        new_app = str(apps[0])
        if not verify_macos_app(new_app):
            subprocess.run(["hdiutil", "detach", mnt], capture_output=True)
            return False, "新版签名或公证校验未通过，已中止(防篡改)"
        helper = Path(tempfile.gettempdir()) / f"voicelog_update_helper_{os.getpid()}.sh"
        helper.write_text(_HELPER, encoding="utf-8")
        helper.chmod(0o755)
        extra = extra_wait_pid if extra_wait_pid and extra_wait_pid != pid else 0
        clean = str(dmg_path) if cleanup_dmg else ""
        subprocess.Popen(
            ["/bin/bash", str(helper), str(pid), str(extra), installed_app, new_app, mnt, clean],
            start_new_session=True,
        )
        return True, ""
    except Exception as e:
        subprocess.run(["hdiutil", "detach", mnt], capture_output=True)
        return False, f"{type(e).__name__}: {e}"


# ============================================================================
#  Windows：跑新 Setup.exe(Inno 自己覆盖)，本进程退出
# ============================================================================
def run_windows_installer(exe_path: str) -> bool:
    try:
        subprocess.Popen([exe_path], close_fds=True)
        return True
    except Exception:
        return False
