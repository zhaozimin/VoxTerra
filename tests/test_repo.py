#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 标准库 unittest/re/subprocess；git 给出入库的文件清单，系统自带的 bash 跑脚本
[OUTPUT]: 可执行测试套件——源文件都有头部说明，CLAUDE.md 的清单与文件一一对应，脚本能在 bash 3.2 里跑，版本号只有一处，
         机器名不变
[POS]: tests/ 里看守仓库本身的一项：文件增删改名而文档没跟上，这里就不通过
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MARK = "[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md"
SOURCES = {".py", ".swift", ".sh", ".spec", ".iss", ".yml"}
HOME = Path("CLAUDE.md")


def tracked() -> list[Path]:
    """入库的文件，路径相对仓库根。已经删掉、还没提交的不算。"""
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True, text=True).stdout
    return [Path(p) for p in out.split("\0") if p and (ROOT / p).exists()]


def members(doc: Path) -> list[Path]:
    """清单里写到的文件与文件夹。根文档逐行写「名字 - 用途」；
    模块文档逐行写「- `名字`: 用途」，「### `子目录/`」之后的都在那个子目录里。"""
    text = (ROOT / doc).read_text(encoding="utf-8")
    if doc == HOME:
        return [Path(name) for name in re.findall(r"^(\S+?)/?\s+- ", text, re.M)]
    found, base = [], doc.parent
    for line in text.splitlines():
        if line.startswith("#"):
            sub = re.match(r"#+ `(.+/)`", line)
            base = doc.parent / sub[1] if sub else doc.parent
        elif name := re.match(r"- `([^`]+)`: \S", line):
            found.append(base / name[1])
    return found


class TestDocs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = tracked()
        cls.docs = [f for f in cls.files if f.name == "CLAUDE.md"]
        cls.modules = {d.parent for d in cls.docs}

    def home_of(self, path: Path) -> Path:
        """离它最近的、有 CLAUDE.md 的上级文件夹。"""
        return next(p for p in path.parents if p in self.modules)

    def test_every_source_file_says_what_it_is(self):
        for f in self.files:
            if f.suffix in SOURCES:
                head = "\n".join((ROOT / f).read_text(encoding="utf-8").splitlines()[:40])
                with self.subTest(file=str(f)):
                    self.assertEqual([m for m in ("[INPUT]: ", "[OUTPUT]: ", "[POS]: ", MARK) if m not in head], [])

    def test_every_folder_belongs_to_a_module(self):
        """顶层文件夹各有一份 CLAUDE.md，根文档逐一列出它们与顶层文件。"""
        top = {f.parts[0] for f in self.files} - {"CLAUDE.md"}
        self.assertEqual({m.parts[0] for m in self.modules if m.parts}, {n for n in top if (ROOT / n).is_dir()})
        self.assertEqual(sorted(map(str, members(HOME))), sorted(top))

    def test_member_lists_match_the_files(self):
        for doc in self.docs:
            if doc == HOME:
                continue
            listed = members(doc)
            mine = [f for f in self.files if f != doc and self.home_of(f) == doc.parent]
            mine += [m for m in self.modules if m.parts and m != doc.parent and self.home_of(m) == doc.parent]     # 下级模块
            with self.subTest(doc=str(doc)):
                self.assertEqual([str(m) for m in listed if listed.count(m) > 1], [], "写了两遍")
                self.assertEqual([str(m) for m in listed if not any(m == f or m in f.parents for f in mine)], [], "并不存在")
                self.assertEqual([str(f) for f in mine if not any(m == f or m in f.parents for m in listed)], [], "没有写到")

    def test_links_up_and_the_fixed_mark(self):
        for doc in self.docs:
            text = (ROOT / doc).read_text(encoding="utf-8")
            with self.subTest(doc=str(doc)):
                self.assertIn(MARK, text)
                if doc != HOME:
                    up = re.search(r"^> L2 \| 父级: (\S+)$", text, re.M)
                    self.assertIsNotNone(up, "没有写父级")
                    self.assertEqual((ROOT / doc.parent / up[1]).resolve(), ROOT / self.home_of(doc.parent) / "CLAUDE.md")


class TestPackaging(unittest.TestCase):
    def test_scripts_run_in_the_bash_that_ships_with_macos(self):
        for f in tracked():
            if f.suffix == ".sh":
                with self.subTest(file=str(f)):
                    self.assertEqual(subprocess.run(["/bin/bash", "-n", str(ROOT / f)]).returncode, 0)
                    # bash 3.2 会把紧跟在 $名字 后面的全角字当成名字的一部分，要写成 ${名字}
                    self.assertEqual(re.findall(r"\$\w+[^\x00-\x7f].*", (ROOT / f).read_text(encoding="utf-8"), re.A), [])

    def test_packaging_reads_the_one_version_number(self):
        version = re.search(r'^VERSION = "(.+)"$', (ROOT / "voicelog/engine.py").read_text(encoding="utf-8"), re.M)[1]
        out = subprocess.run(["/bin/bash", "-c", 'source packaging/macos/common.sh && echo "$VER"'],
                             cwd=ROOT, capture_output=True, text=True)
        self.assertEqual((out.stdout.strip(), out.stderr), (version, ""))
        self.assertTrue((ROOT / "CHANGELOG.md").read_text(encoding="utf-8").split("\n## ")[1].startswith(f"v{version} "),
                        "CHANGELOG 最上面一条不是当前版本")

    def test_machine_names_stay_the_same(self):
        """老用户的数据与麦克风授权、官网的下载链接都认这些名字，改一个字就全部失联。显示名「言壤」不在此列。"""
        for file, name in (
            ("packaging/macos/VoiceLog.spec", 'bundle_identifier="com.zhaozimin.voicelog"'),
            ("packaging/macos/VoiceLog.spec", 'name="VoiceLog.app"'),
            ("voicelog/storage.py", '"Library" / "Application Support" / "VoiceLog"'),
            ("mac/Sources/YanRang/Bridge.swift", '"Library/Application Support/VoiceLog"'),
            ("voicelog/auto_update.py", '"VoiceLog-macOS.dmg"'),
            ("README.md", "releases/latest/download/VoiceLog-macOS.dmg"),
        ):
            with self.subTest(file=file):
                self.assertIn(name, (ROOT / file).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
