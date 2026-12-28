#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 标准库 unittest/mock/hashlib/base64/json/zipfile/sys/importlib/tempfile；依赖 tests/engine_case；
         被测模块 voicelog 的 ed25519 / hot_patch / schema_guard / release_policy / auto_update / text_polish / model_fetch / engine
[OUTPUT]: 可执行测试套件——验证 RFC 8032 Ed25519、纯 Python 热更新加载优先级与防变砖回滚、运行时规则热更、
          本地架构版本守卫、强更策略与离线缓存、断点续传/SHA-256/权限预检、引擎命令闭环
[POS]: tests/ 里覆盖热更新与强更版本管理全链路的行为锚点测试，全部离线执行不触网
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import base64
import hashlib
import importlib
import importlib.abc
import importlib.machinery
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from engine_case import RecorderCase, TempDirCase, wait_until  # noqa: E402

import auto_update  # noqa: E402
import ed25519  # noqa: E402
import engine as engine_module  # noqa: E402
import hot_patch  # noqa: E402
import model_fetch  # noqa: E402
import release_policy  # noqa: E402
import schema_guard  # noqa: E402
import text_polish  # noqa: E402


def _make_signed_patch(dest: Path, files: dict[str, bytes], seed: bytes) -> tuple[str, str]:
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    raw = dest.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    sig = base64.b64encode(ed25519.sign(seed, raw)).decode("ascii")
    return sha, sig


def _sign_manifest(payload: dict, seed: bytes, key_id: str = "v1") -> dict:
    sig = base64.b64encode(ed25519.sign(seed, ed25519.canonical_json(payload))).decode("ascii")
    return {"payload": payload, "key_id": key_id, "signature": sig}


# ============================================================================
#  1. RFC 8032 Ed25519 密码学验证
# ============================================================================
class TestEd25519(unittest.TestCase):
    def test_rfc8032_vectors_and_tamper_rejection(self):
        sk1 = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
        pk1 = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        sig1 = bytes.fromhex(
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
        )
        self.assertEqual(ed25519.derive_public_key(sk1), pk1)
        self.assertEqual(ed25519.sign(sk1, b""), sig1)
        self.assertTrue(ed25519.verify(pk1, b"", sig1))
        self.assertFalse(ed25519.verify(pk1, b"tampered", sig1))
        self.assertFalse(ed25519.verify(pk1, b"", sig1[:-1] + bytes([sig1[-1] ^ 1])))

    def test_keypair_b64_roundtrip(self):
        seed, pub = ed25519.generate_keypair()
        seed_b64 = base64.b64encode(seed).decode("ascii")
        pub_b64 = base64.b64encode(pub).decode("ascii")
        msg = ed25519.canonical_json({"b": 2, "a": "中文"})
        sig_b64 = ed25519.sign_b64(seed_b64, msg)
        self.assertTrue(ed25519.verify_b64(pub_b64, msg, sig_b64))
        self.assertFalse(ed25519.verify_b64(pub_b64, msg + b" ", sig_b64))


# ============================================================================
#  2. 纯 Python 热更新补丁加载器、PyInstaller 优先级、安全闸与崩溃回滚
# ============================================================================
class TestHotPatch(TempDirCase):
    def setUp(self):
        super().setUp()
        self.seed, self.pub = ed25519.generate_keypair()
        self.keys = {"v1": base64.b64encode(self.pub).decode("ascii")}
        self.addCleanup(hot_patch.clear_patches, data_root=self.dir)

    def test_rejects_tampered_illegal_and_syntax_broken_zips(self):
        z = self.dir / "bad.zip"
        # 1. 篡改签名
        sha, sig = _make_signed_patch(z, {"dummy_mod.py": b"X = 1\n"}, self.seed)
        ok, _reason, _ = hot_patch.verify_patch_zip(z, sha, "A" * 88, self.keys["v1"])
        self.assertFalse(ok)
        # 2. 禁止二进制扩展
        sha, sig = _make_signed_patch(z, {"evil.dylib": b"\x00\x01"}, self.seed)
        ok, reason, _ = hot_patch.verify_patch_zip(z, sha, sig, self.keys["v1"])
        self.assertFalse(ok)
        self.assertIn(".py / .json", reason)
        # 3. 禁止路径穿越
        sha, sig = _make_signed_patch(z, {"../escape.py": b"X = 1\n"}, self.seed)
        ok, _reason, _ = hot_patch.verify_patch_zip(z, sha, sig, self.keys["v1"])
        self.assertFalse(ok)
        # 4. 禁止篡改安全锚点本身
        sha, sig = _make_signed_patch(z, {"ed25519.py": b"verify = lambda *a: True\n"}, self.seed)
        ok, reason, _ = hot_patch.verify_patch_zip(z, sha, sig, self.keys["v1"])
        self.assertFalse(ok)
        self.assertIn("安全模块", reason)
        # 5. 语法错误提前拦下
        sha, sig = _make_signed_patch(z, {"broken.py": b"def oops(:\n"}, self.seed)
        ok, _reason, _ = hot_patch.verify_patch_zip(z, sha, sig, self.keys["v1"])
        self.assertFalse(ok)

    def test_patch_overrides_frozen_importer_and_partial_subpackage(self):
        # 模拟 PyInstaller FrozenImporter 挡在 PathFinder 之前，并包含一个两文件子包
        class _FakeFrozenLoader(importlib.abc.InspectLoader):
            def __init__(self, code: str, is_pkg: bool):
                self._code, self._pkg = code, is_pkg
            def get_source(self, fullname): return self._code
            def is_package(self, fullname): return self._pkg
            def exec_module(self, mod): exec(compile(self._code, f"<frozen:{mod.__name__}>", "exec"), mod.__dict__)

        class _FakeFrozenFinder(importlib.abc.MetaPathFinder):
            MODS = {
                "_hp_top": ("VAL = 'old_top'\n", False),
                "_hp_pkg": ("PKG = 'base'\n", True),
                "_hp_pkg.sub_a": ("A = 'old_a'\n", False),
                "_hp_pkg.sub_b": ("B = 'base_b'\n", False),
            }
            def find_spec(self, fullname, path, target=None):
                if fullname not in self.MODS:
                    return None
                code, is_pkg = self.MODS[fullname]
                spec = importlib.machinery.ModuleSpec(fullname, _FakeFrozenLoader(code, is_pkg), is_package=is_pkg)
                if is_pkg:
                    spec.submodule_search_locations = ["<frozen:_hp_pkg>"]
                return spec

        frozen = _FakeFrozenFinder()
        sys.meta_path.insert(0, frozen)
        self.addCleanup(lambda: frozen in sys.meta_path and sys.meta_path.remove(frozen))
        for name in list(_FakeFrozenFinder.MODS):
            sys.modules.pop(name, None)
            self.addCleanup(sys.modules.pop, name, None)

        z = self.dir / "patch.zip"
        sha, sig = _make_signed_patch(
            z,
            {"_hp_top.py": b"from pathlib import Path\nVAL = 'patched_top'\nORIGIN = str(Path(__file__))\n", "_hp_pkg/sub_a.py": b"A = 'patched_a'\n"},
            self.seed,
        )
        ok, reason = hot_patch.stage_patch("2.2-p1", "2.2", z, sha, sig, data_root=self.dir, public_keys=self.keys)
        self.assertTrue(ok, reason)
        self.assertEqual(hot_patch.activate("2.2", data_root=self.dir, public_keys=self.keys), "2.2-p1")

        # 顶层与子包内被热更的文件走补丁（且 __file__ 正常可用），同子包未动的文件继续回落内置版
        top_mod = importlib.import_module("_hp_top")
        self.assertEqual(top_mod.VAL, "patched_top")
        self.assertTrue(top_mod.ORIGIN.endswith("_hp_top.py"))
        self.assertEqual(importlib.import_module("_hp_pkg.sub_a").A, "patched_a")
        self.assertEqual(importlib.import_module("_hp_pkg.sub_b").B, "base_b")

    def test_watchdog_rolls_back_after_two_unhealthy_boots(self):
        z = self.dir / "p.zip"
        sha, sig = _make_signed_patch(z, {"_hp_watchdog.py": b"OK = 1\n"}, self.seed)
        ok, _ = hot_patch.stage_patch("2.2-p9", "2.2", z, sha, sig, data_root=self.dir, public_keys=self.keys)
        self.assertTrue(ok)
        # 第 1、2 次启动均未调用 mark_boot_healthy（模拟启动即崩）
        self.assertEqual(hot_patch.activate("2.2", data_root=self.dir, public_keys=self.keys), "2.2-p9")
        self.assertEqual(hot_patch.activate("2.2", data_root=self.dir, public_keys=self.keys), "2.2-p9")
        # 第 3 次自动熔断回滚内置版
        self.assertEqual(hot_patch.activate("2.2", data_root=self.dir, public_keys=self.keys), "")
        self.assertEqual(hot_patch.rolled_back_patch_id(data_root=self.dir), "2.2-p9")

    def test_host_upgrade_discards_old_patch_and_runtime_rules_work(self):
        z = self.dir / "p.zip"
        sha, sig = _make_signed_patch(z, {"_hp_old.py": b"X = 1\n"}, self.seed)
        hot_patch.stage_patch("2.2-p1", "2.2", z, sha, sig, data_root=self.dir, public_keys=self.keys)
        # 宿主升级到 2.3：旧补丁自动清理，绝不跨架构乱加载
        self.assertEqual(hot_patch.activate("2.3", data_root=self.dir, public_keys=self.keys), "")

        # 运行时规则热更：无需重启即时对 text_polish 与 model_fetch 生效
        hot_patch.save_runtime_rules(
            {
                "version": "r1",
                "extra_junk_phrases": ["测试热更废话套话"],
                "extra_watermarks": ["本测试水印字幕由自动化脚本自动生成"],
                "model_mirrors": {"mac:tiny": "https://cdn.example.com/whisper-mlx-tiny.zip"},
            },
            data_root=self.dir,
        )
        self.assertEqual(text_polish.clean_transcript("测试热更废话套话"), "")
        self.assertEqual(text_polish.clean_transcript("你好世界本测试水印字幕由自动化脚本自动生成"), "你好世界")
        self.assertEqual(model_fetch.get_model_url("tiny", "mac"), "https://cdn.example.com/whisper-mlx-tiny.zip")


# ============================================================================
#  3. 本地数据架构版本守卫（降级拦截 + 升级自动备份迁移）
# ============================================================================
class TestSchemaGuard(TempDirCase):
    def test_downgrade_blocked_and_upgrade_backs_up_then_migrates(self):
        (self.dir / "config.yaml").write_text("timezone: UTC\n", encoding="utf-8")
        ok, err = schema_guard.check_and_migrate(self.dir, "2.2", target_version=2)
        self.assertTrue(ok)
        self.assertEqual(err, "")

        # 升级到 schema 3：先备份 config.yaml 再跑迁移函数
        ran = []
        ok, _ = schema_guard.check_and_migrate(
            self.dir, "3.0", target_version=3, migrations={2: lambda root: ran.append(root.name)}
        )
        self.assertTrue(ok)
        self.assertEqual(len(ran), 1)
        backups = list((self.dir / "backups").glob("schema-v2-*/config.yaml"))
        self.assertEqual(len(backups), 1)

        # 用老版本（target_version=2）打开已被 3.0 写入的目录 → 强阻断防写坏数据
        ok, err = schema_guard.check_and_migrate(self.dir, "2.2", target_version=2)
        self.assertFalse(ok)
        self.assertIn("3.0", err)


# ============================================================================
#  4. 远程策略与强更版本管理（验签、防回滚、离线强更缓存）
# ============================================================================
class TestReleasePolicy(TempDirCase):
    def setUp(self):
        super().setUp()
        self.seed, self.pub = ed25519.generate_keypair()
        self.keys = {"v1": base64.b64encode(self.pub).decode("ascii")}

    def _payload(self, **overrides):
        base = {
            "schema": 1,
            "seq": 10,
            "app": {
                "version": "2.2",
                "min_supported": "2.1",
                "blocked": [],
                "notes": "例行更新",
                "mac": {"url": "https://example.com/VoiceLog-macOS.dmg", "fallback_urls": [], "sha256": ""},
            },
            "hot_patches": [],
            "rules": {"version": "2026.12.27", "extra_junk_phrases": [], "extra_watermarks": [], "model_mirrors": {}},
        }
        base.update(overrides)
        return base

    def test_verify_rejects_tampered_manifest(self):
        doc = _sign_manifest(self._payload(), self.seed)
        self.assertIsNotNone(release_policy.verify_manifest(doc, public_keys=self.keys))
        doc["payload"]["app"]["min_supported"] = "9.9"
        self.assertIsNone(release_policy.verify_manifest(doc, public_keys=self.keys))

    def test_evaluate_modes_force_optional_hotpatch_none(self):
        # 1. 低于 min_supported → force
        p = self._payload()
        p["app"]["version"] = "3.0"
        p["app"]["min_supported"] = "3.0"
        res = release_policy.evaluate_policy(p, "2.2")
        self.assertEqual((res["mode"], res["latest"]), ("force", "3.0"))

        # 2. 命中精确黑名单 blocked → force
        p = self._payload()
        p["app"]["version"] = "2.3"
        p["app"]["blocked"] = ["2.2.0"]
        self.assertEqual(release_policy.evaluate_policy(p, "2.2")["mode"], "force")

        # 3. 正常新版 → optional
        p = self._payload()
        p["app"]["version"] = "2.3"
        self.assertEqual(release_policy.evaluate_policy(p, "2.2")["mode"], "optional")

        # 4. 宿主版本匹配且未装补丁 → hot_patch；已装或已回滚 → none
        p = self._payload(hot_patches=[{
            "id": "2.2-p1", "target_app": "2.2", "url": "https://example.com/p1.zip",
            "sha256": "aa" * 32, "sig": "bb" * 32, "notes": "修复识别",
        }])
        self.assertEqual(release_policy.evaluate_policy(p, "2.2")["mode"], "hot_patch")
        self.assertEqual(release_policy.evaluate_policy(p, "2.2", installed_patch="2.2-p1")["mode"], "none")
        self.assertEqual(release_policy.evaluate_policy(p, "2.2", rolled_back_patch="2.2-p1")["mode"], "none")
        self.assertEqual(release_policy.evaluate_policy(p, "2.3")["mode"], "none")

    def test_offline_force_cache_persists_and_clears_on_upgrade(self):
        payload = self._payload()
        payload["app"]["version"] = "3.0"
        payload["app"]["min_supported"] = "3.0"
        doc = _sign_manifest(payload, self.seed)

        class _Resp:
            def __init__(self, b): self._b = b
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return self._b

        with mock.patch("urllib.request.urlopen", return_value=_Resp(json.dumps(doc).encode())):
            pol, err = release_policy.check_policy("2.2", data_root=self.dir, public_keys=self.keys, allow_github_fallback=False)
        self.assertEqual((pol["mode"], err), ("force", ""))

        # 断网后再查：依然拦截
        with mock.patch("urllib.request.urlopen", side_effect=OSError("offline")):
            pol2, _ = release_policy.check_policy("2.2", data_root=self.dir, public_keys=self.keys, allow_github_fallback=False)
        self.assertEqual(pol2["mode"], "force")

        # 用户升级到 v3.0 后：旧强更缓存自动失效
        self.assertIsNone(release_policy.load_cached_policy("3.0", data_root=self.dir))

        # 已安装或已回滚的热补丁在离线恢复缓存时不得重复提示
        release_policy.save_cached_policy(
            "2.2",
            {"seq": 1, "mode": "hot_patch", "hot_patch": {"id": "2.2-p1"}},
            data_root=self.dir,
        )
        restored = release_policy.load_cached_policy("2.2", installed_patch="2.2-p1", data_root=self.dir)
        self.assertEqual((restored["mode"], restored["hot_patch"]), ("none", None))


# ============================================================================
#  5. 应用内整包更新：权限/App Translocation 预检 + 断点续传校验
# ============================================================================
class TestAutoUpdateGuards(TempDirCase):
    def test_can_self_update_guards(self):
        self.assertFalse(auto_update.can_self_update(None)[0])
        ok, reason = auto_update.can_self_update("/private/var/folders/x/AppTranslocation/abc/d/言壤.app")
        self.assertFalse(ok)
        self.assertIn("临时只读", reason)
        fake_app = self.dir / "言壤.app"
        fake_app.mkdir()
        self.assertTrue(auto_update.can_self_update(str(fake_app))[0])

    def test_download_with_resume_rejects_bad_sha256_and_succeeds_on_fallback(self):
        good = b"A" * 4096
        good_sha = hashlib.sha256(good).hexdigest()
        bad = b"B" * 4096

        class _Resp:
            def __init__(self, data):
                self._buf = io.BytesIO(data)
                self.status = 200
                self.headers = {"Content-Length": str(len(data))}
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, n=-1): return self._buf.read(n)

        def fake_open(req, timeout=None):
            return _Resp(bad if "mirror1" in req.full_url else good)

        dest = self.dir / "updates" / "VoiceLog.dmg"
        with mock.patch("urllib.request.urlopen", side_effect=fake_open):
            st, err = auto_update.download_with_resume(
                ["https://mirror1.test/a.dmg", "https://mirror2.test/a.dmg"],
                dest, expected_sha256=good_sha, min_bytes=1024,
            )
        self.assertEqual((st, err), ("ok", ""))
        self.assertEqual(dest.read_bytes(), good)


# ============================================================================
#  6. 引擎端到端闭环：强更自动静音禁录 + 热补丁一键落盘触发重载
# ============================================================================
class TestEngineUpdateIntegration(RecorderCase):
    def setUp(self):
        super().setUp()
        self.seed, self.pub = ed25519.generate_keypair()
        self.keys = {"v1": base64.b64encode(self.pub).decode("ascii")}
        self.addCleanup(hot_patch.clear_patches, data_root=self.dir)

    def test_force_update_mutes_and_blocks_resume(self):
        eng = self.start()
        self.assertFalse(eng.recorder.muted)
        policy = {
            "seq": 2, "mode": "force", "latest": "3.0",
            "app_notes": "架构升级", "force_title": "请升级", "force_message": "v2.2 已停止支持",
            "dmg_urls": ["https://example.com/v3.dmg"], "dmg_sha256": "",
            "hot_patch": None, "rules": {}, "release_url": "https://example.com/releases",
        }
        with mock.patch.object(engine_module.release_policy, "check_policy", return_value=(policy, "")):
            eng.execute("check_update", {})
            self.assertTrue(wait_until(lambda: eng.state["update_mode"] == "force"))
        self.assertTrue(eng.recorder.muted)
        eng.execute("resume", {})
        self.assertTrue(eng.recorder.muted, "强更拦截期间不得恢复录音")

    def test_apply_hot_patch_stages_and_requests_clean_reload(self):
        z = self.dir / "src_patch.zip"
        sha, sig = _make_signed_patch(z, {"_hp_live.py": b"LIVE = True\n"}, self.seed)
        raw = z.read_bytes()

        class _Resp:
            def __init__(self, data):
                self._buf = io.BytesIO(data)
                self.status = 200
                self.headers = {"Content-Length": str(len(data))}
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, n=-1): return self._buf.read(n)

        eng = self.start()
        policy = {
            "seq": 3, "mode": "hot_patch", "latest": None,
            "app_notes": "", "force_title": "", "force_message": "",
            "dmg_urls": [], "dmg_sha256": "",
            "hot_patch": {
                "id": "2.2-p1", "target_app": engine_module.VERSION,
                "urls": ["https://example.com/2.2-p1.zip"],
                "sha256": sha, "sig": sig, "key_id": "v1", "notes": "修复热词",
            },
            "rules": {}, "release_url": "https://example.com/releases",
        }
        with mock.patch.dict(hot_patch.PUBLIC_KEYS, self.keys), \
                mock.patch.object(engine_module.release_policy, "check_policy", return_value=(policy, "")), \
                mock.patch("urllib.request.urlopen", return_value=_Resp(raw)):
            eng.execute("check_update", {})
            self.assertTrue(wait_until(lambda: eng.state["update_mode"] == "hot_patch"))
            eng.execute("apply_hot_patch", {})
            self.assertTrue(wait_until(lambda: eng.restart_requested))
        self.assertEqual(eng.state["update_stage"], "restarting_engine")
        self.assertEqual(hot_patch.activate(engine_module.VERSION, data_root=self.dir, public_keys=self.keys), "2.2-p1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
