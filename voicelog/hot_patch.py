#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 hashlib/importlib/json/shutil/sys/zipfile/pathlib；依赖 ed25519、storage、update_check
[OUTPUT]: 对外提供 EXIT_HOT_RELOAD / PUBLIC_KEYS / verify_patch_zip / stage_patch / activate / mark_boot_healthy /
          active_patch_id / rolled_back_patch_id / clear_patches / save_runtime_rules / load_runtime_rules
[POS]: 纯 Python 热更新补丁加载器与规则热更层。启动时在导入业务模块前校验 Ed25519 签名并把已验字节挂到 sys.meta_path[0]，
       优先于 PyInstaller FrozenImporter 生效；连续两次启动未标记健康时自动回滚内置代码，杜绝坏补丁变砖。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.abc
import importlib.machinery
import json
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Any

import ed25519
import update_check
from storage import atomic_write_text, data_dir

EXIT_HOT_RELOAD = 42
MAX_PATCH_BYTES = 5 << 20
MAX_BOOT_FAILURES = 2
PUBLIC_KEYS: dict[str, str] = {
    "v1": "0qQXEIjpUOOsrB08VwSMrrKuo5c1mvGUdLIew43SCXU=",
}
_FORBIDDEN_FILES = {"ed25519.py", "hot_patch.py"}
_ALLOWED_SUFFIXES = {".py", ".json"}

_ACTIVE_PATCH_ID = ""
_RULES_CACHE: tuple[str, float, dict[str, Any]] = ("", -1.0, {})


def _patch_dir(root: Path | None = None) -> Path:
    return (root or data_dir()) / "patches"


def _active_file(root: Path | None = None) -> Path:
    return _patch_dir(root) / "active.json"


def _rules_file(root: Path | None = None) -> Path:
    return (root or data_dir()) / "runtime_rules.json"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def _safe_entry_name(name: str) -> bool:
    if not name or name.startswith("/") or "\\" in name:
        return False
    parts = Path(name).parts
    return bool(parts) and all(p not in ("", ".", "..") for p in parts)


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    return ((info.external_attr >> 16) & 0o170000) == 0o120000


def verify_patch_zip(
    zip_path: Path | str,
    expected_sha256: str,
    sig_b64: str,
    public_key_b64: str = PUBLIC_KEYS["v1"],
) -> tuple[bool, str, dict[str, bytes]]:
    """校验补丁 zip 的体积、SHA-256、Ed25519 签名、条目白名单与 Python 语法。返回 (通过, 原因, {相对路径: 字节})。"""
    p = Path(zip_path)
    try:
        raw = p.read_bytes()
    except OSError as e:
        return False, f"读取补丁文件失败：{e.strerror or type(e).__name__}", {}
    if not raw or len(raw) > MAX_PATCH_BYTES:
        return False, "补丁文件为空或超过 5 MB 上限", {}
    digest = hashlib.sha256(raw).hexdigest().lower()
    if not expected_sha256 or digest != expected_sha256.strip().lower():
        return False, "补丁 SHA-256 校验失败", {}
    if not sig_b64 or not ed25519.verify_b64(public_key_b64, raw, sig_b64):
        return False, "补丁 Ed25519 签名校验失败", {}

    files: dict[str, bytes] = {}
    total_uncompressed = 0
    try:
        with zipfile.ZipFile(p, "r") as z:
            for info in z.infolist():
                if info.is_dir():
                    continue
                if not _safe_entry_name(info.filename) or _is_symlink(info):
                    return False, f"补丁包含非法路径或符号链接：{info.filename}", {}
                if info.filename in _FORBIDDEN_FILES:
                    return False, f"禁止热更底层安全模块：{info.filename}", {}
                if Path(info.filename).suffix not in _ALLOWED_SUFFIXES:
                    return False, f"补丁只允许 .py / .json 文件：{info.filename}", {}
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_PATCH_BYTES:
                    return False, "补丁解压体积超过 5 MB 上限", {}
                content = z.read(info)
                if info.filename.endswith(".py"):
                    compile(content.decode("utf-8"), f"<patch:{info.filename}>", "exec")
                files[info.filename] = content
    except (zipfile.BadZipFile, SyntaxError, UnicodeDecodeError, OSError) as e:
        return False, f"补丁内容无效：{type(e).__name__}: {e}", {}

    if not files:
        return False, "补丁包为空", {}
    return True, "", files


class _MemoryPatchLoader(importlib.abc.InspectLoader):
    """直接从内存里已验签的源码字节加载模块，消除校验后被磁盘篡改的窗口。"""

    def __init__(self, source_bytes: bytes, origin: str, is_pkg: bool):
        self._bytes = source_bytes
        self._origin = origin
        self._is_pkg = is_pkg

    def get_source(self, fullname: str) -> str:
        return self._bytes.decode("utf-8")

    def is_package(self, fullname: str) -> bool:
        return self._is_pkg

    def get_code(self, fullname: str) -> Any:
        return compile(self.get_source(fullname), self._origin, "exec")

    def exec_module(self, module: Any) -> None:
        if not getattr(module, "__file__", None):
            module.__file__ = self._origin
        code = self.get_code(module.__name__)
        exec(code, module.__dict__)


class _MemoryZipPatchFinder(importlib.abc.MetaPathFinder):
    """插在 sys.meta_path[0]，优先于 PyInstaller FrozenImporter 与磁盘 PathFinder，且支持子包内单文件热更。"""

    def __init__(self, files: dict[str, bytes], origin_zip: str):
        self._modules: dict[str, tuple[bytes, str, bool]] = {}
        self._origin_zip = origin_zip
        for rel, content in files.items():
            if not rel.endswith(".py"):
                continue
            parts = Path(rel).with_suffix("").parts
            if parts[-1] == "__init__":
                mod_name = ".".join(parts[:-1])
                is_pkg = True
            else:
                mod_name = ".".join(parts)
                is_pkg = False
            if mod_name:
                self._modules[mod_name] = (content, f"{origin_zip}/{rel}", is_pkg)

    def find_spec(self, fullname: str, path: Any, target: Any = None) -> importlib.machinery.ModuleSpec | None:
        entry = self._modules.get(fullname)
        if entry is None:
            return None
        content, origin, is_pkg = entry
        loader = _MemoryPatchLoader(content, origin, is_pkg)
        spec = importlib.machinery.ModuleSpec(fullname, loader, origin=origin, is_package=is_pkg)
        spec.has_location = True
        if is_pkg:
            # 保留未打补丁的同包内置子模块可继续回落加载
            spec.submodule_search_locations = [origin.rsplit("/", 1)[0]]
        return spec


def _uninstall_finders() -> None:
    sys.meta_path[:] = [f for f in sys.meta_path if not isinstance(f, _MemoryZipPatchFinder)]


def _prune_zips(pdir: Path, keep_name: str = "") -> None:
    for item in pdir.glob("*.zip"):
        if item.name != keep_name:
            with contextlib.suppress(OSError):
                item.unlink()


def stage_patch(
    patch_id: str,
    target_app: str,
    zip_path: Path | str,
    expected_sha256: str,
    sig_b64: str,
    *,
    key_id: str = "v1",
    data_root: Path | None = None,
    public_keys: dict[str, str] = PUBLIC_KEYS,
) -> tuple[bool, str]:
    """验签后把补丁原子落盘为待启用状态；下次引擎启动时生效。"""
    pub = public_keys.get(key_id)
    if not pub:
        return False, f"不认识的签名密钥编号：{key_id}"
    ok, reason, _ = verify_patch_zip(zip_path, expected_sha256, sig_b64, pub)
    if not ok:
        return False, reason

    pdir = _patch_dir(data_root)
    pdir.mkdir(parents=True, exist_ok=True)
    safe_id = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in patch_id)
    if not safe_id:
        return False, "补丁编号为空"
    dest = pdir / f"{safe_id}.zip"
    tmp = pdir / f".{safe_id}.zip.tmp"
    shutil.copyfile(zip_path, tmp)
    tmp.replace(dest)

    state = {
        "id": patch_id,
        "file": dest.name,
        "target_app": target_app,
        "sha256": expected_sha256.strip().lower(),
        "sig": sig_b64.strip(),
        "key_id": key_id,
        "boot_failures": 0,
        "healthy": False,
        "rolled_back_id": "",
    }
    atomic_write_text(_active_file(data_root), json.dumps(state, ensure_ascii=False, indent=2))
    _prune_zips(pdir, keep_name=dest.name)
    return True, ""


def activate(
    base_version: str,
    *,
    data_root: Path | None = None,
    public_keys: dict[str, str] = PUBLIC_KEYS,
) -> str:
    """在导入业务模块前激活已验签补丁；带启动看门狗，连续失败自动回滚。返回已激活补丁 id 或空串。"""
    global _ACTIVE_PATCH_ID
    _ACTIVE_PATCH_ID = ""
    _uninstall_finders()

    active_path = _active_file(data_root)
    state = _read_json(active_path)
    patch_id = str(state.get("id") or "").strip()
    if not patch_id:
        return ""

    target_app = str(state.get("target_app") or "").strip()
    if not target_app or not update_check.same_version(target_app, base_version):
        clear_patches(data_root=data_root)
        return ""

    healthy = bool(state.get("healthy"))
    failures = int(state.get("boot_failures") or 0)
    if not healthy and failures >= MAX_BOOT_FAILURES:
        state.update(id="", file="", healthy=False, rolled_back_id=patch_id)
        with contextlib.suppress(OSError):
            atomic_write_text(active_path, json.dumps(state, ensure_ascii=False, indent=2))
        return ""

    key_id = str(state.get("key_id") or "v1")
    pub = public_keys.get(key_id, "")
    zip_file = _patch_dir(data_root) / str(state.get("file") or f"{patch_id}.zip")
    ok, _reason, files = verify_patch_zip(
        zip_file, str(state.get("sha256") or ""), str(state.get("sig") or ""), pub
    )
    if not ok:
        state.update(id="", file="", healthy=False, rolled_back_id=patch_id)
        with contextlib.suppress(OSError):
            atomic_write_text(active_path, json.dumps(state, ensure_ascii=False, indent=2))
        return ""

    if not healthy:
        state["boot_failures"] = failures + 1
        with contextlib.suppress(OSError):
            atomic_write_text(active_path, json.dumps(state, ensure_ascii=False, indent=2))

    sys.meta_path.insert(0, _MemoryZipPatchFinder(files, str(zip_file)))
    _ACTIVE_PATCH_ID = patch_id
    return patch_id


def mark_boot_healthy(*, data_root: Path | None = None) -> None:
    """引擎进入健康主循环后调用，清零启动失败计数。"""
    if not _ACTIVE_PATCH_ID:
        return
    active_path = _active_file(data_root)
    state = _read_json(active_path)
    if state.get("id") != _ACTIVE_PATCH_ID:
        return
    if state.get("healthy") and state.get("boot_failures") == 0:
        return
    state["healthy"] = True
    state["boot_failures"] = 0
    with contextlib.suppress(OSError):
        atomic_write_text(active_path, json.dumps(state, ensure_ascii=False, indent=2))


def clear_patches(*, data_root: Path | None = None) -> None:
    global _ACTIVE_PATCH_ID
    _ACTIVE_PATCH_ID = ""
    _uninstall_finders()
    pdir = _patch_dir(data_root)
    if pdir.exists():
        _prune_zips(pdir)
        with contextlib.suppress(OSError):
            _active_file(data_root).unlink()


def active_patch_id() -> str:
    return _ACTIVE_PATCH_ID


def rolled_back_patch_id(*, data_root: Path | None = None) -> str:
    return str(_read_json(_active_file(data_root)).get("rolled_back_id") or "")


# ============================================================================
#  规则与数据热更新（无需重启，仅在 manifest 验签通过后落盘）
# ============================================================================
def save_runtime_rules(rules: dict[str, Any], *, data_root: Path | None = None) -> None:
    global _RULES_CACHE
    if not isinstance(rules, dict):
        return
    clean = {
        "version": str(rules.get("version") or ""),
        "extra_junk_phrases": [str(x).strip() for x in (rules.get("extra_junk_phrases") or []) if str(x).strip()],
        "extra_watermarks": [str(x).strip() for x in (rules.get("extra_watermarks") or []) if str(x).strip()],
        "model_mirrors": {
            str(k).strip(): str(v).strip()
            for k, v in (rules.get("model_mirrors") or {}).items()
            if str(k).strip() and str(v).strip().startswith("https://")
        } if isinstance(rules.get("model_mirrors"), dict) else {},
    }
    path = _rules_file(data_root)
    atomic_write_text(path, json.dumps(clean, ensure_ascii=False, indent=2))
    _RULES_CACHE = ("", -1.0, {})


def load_runtime_rules(*, data_root: Path | None = None) -> dict[str, Any]:
    global _RULES_CACHE
    path = _rules_file(data_root)
    key = str(path)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        if _RULES_CACHE[0] == key and _RULES_CACHE[1] == 0.0:
            return _RULES_CACHE[2]
        _RULES_CACHE = (key, 0.0, {})
        return {}
    if _RULES_CACHE[0] == key and _RULES_CACHE[1] == mtime:
        return _RULES_CACHE[2]
    data = _read_json(path)
    _RULES_CACHE = (key, mtime, data)
    return data
