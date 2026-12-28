# -*- mode: python ; coding: utf-8 -*-
# ============================================================================
#  [INPUT]: 依赖 PyInstaller；voicelog/ 的源码，版本号取自其中的 engine.py
#  [OUTPUT]: dist/VoiceLog.app —— 引擎与 Python 运行时，Apple 芯片专用；同一个可执行文件也承担离线转写
#  [POS]: build.sh 的第一步。界面由下一步嫁接进来，签名在最后统一做。模型不打包，用时下载
#  [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
# ============================================================================
import os
import re
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

SPEC_DIR = os.path.abspath(SPECPATH)                       # packaging/macos
PROJ = os.path.abspath(os.path.join(SPEC_DIR, "..", ".."))  # 仓库根
SRC = os.path.join(PROJ, "voicelog")                       # 源码目录
VERSION = re.search(r'^VERSION = "([0-9.]+)"$', Path(SRC, "engine.py").read_text(encoding="utf-8"), re.M)[1]

datas, binaries, hiddenimports = [], [], []

# --- 重 ML 依赖:整包收集(hook 抓不全的 metallib / jit 模型 / ONNX / PyAV FFmpeg / 拼音词表) ---
for pkg in ("mlx", "mlx_whisper", "speechbrain", "silero_vad", "sounddevice", "sherpa_onnx", "av", "pypinyin"):
    d, b, h = collect_all(pkg)
    datas += d; binaries += b; hiddenimports += h

# torch 体量巨大,交给 PyInstaller 内置 torch hook 处理(收集其 dylib 与数据)。

# --- 项目自身只读资源 ---
datas += [
    (os.path.join(SRC, "assets"), "assets"),
    (os.path.join(SRC, "config.example.yaml"), "."),
]

# --- 离线版:VOICELOG_BUNDLE_MODEL=<模型目录> 时把模型打进 bundle(运行时在 RES/models),零联网 ---
_bundle_model = os.environ.get("VOICELOG_BUNDLE_MODEL")
if _bundle_model and os.path.isdir(_bundle_model):
    datas += [(_bundle_model, "models/whisper-mlx-turbo")]

# --- 动态/懒加载导入:静态分析抓不到,显式补 ---
hiddenimports += [
    "speechbrain.inference.speaker",   # speaker.py 里函数内懒导入
    "objc", "AppKit", "Foundation", "PyObjCTools",  # rumps + 原生窗口
    "AVFoundation", "CoreMedia", "CoreAudio",       # 主动申请麦克风权限
    "sklearn",                          # speechbrain 部分路径会用到
    "scipy.cluster.hierarchy", "scipy.spatial.distance",
]
# 离线转写的代码只在 --batch-worker 时才加载
hiddenimports += ["batch_worker"] + ["diarize." + f.stem for f in Path(SRC, "diarize").glob("*.py") if f.stem != "__init__"]
hiddenimports += collect_submodules("speechbrain")
hiddenimports += collect_submodules("scipy.cluster")
hiddenimports += collect_submodules("scipy.spatial")

a = Analysis(
    [os.path.join(SRC, "voicelog_menubar.py")],
    pathex=[SRC],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "PyQt5", "PyQt6", "PySide2",
              "PySide6", "IPython", "pytest", "notebook", "jupyter"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="VoiceLog",
    console=False,                 # 窗口型 App,无终端
    disable_windowed_traceback=False,
    target_arch="arm64",           # mlx 仅 Apple Silicon
    codesign_identity=None,        # 签名交给 build.sh(由内向外深签)
    entitlements_file=None,
)

coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="VoiceLog")

app = BUNDLE(
    coll,
    name="VoiceLog.app",
    icon=os.path.join(SPEC_DIR, "VoiceLog.icns"),
    bundle_identifier="com.zhaozimin.voicelog",   # ID/磁盘名/数据目录保持 ASCII 稳定,绝不改
    version=VERSION,
    info_plist={
        # 显示名用中文品牌「言壤」(访达/麦克风权限列表所见);磁盘 .app 名与 bundle id 仍 ASCII。
        "CFBundleName": "言壤",
        "CFBundleDisplayName": "言壤",
        "CFBundleShortVersionString": VERSION,
        "CFBundleVersion": VERSION,
        "LSUIElement": True,                 # 菜单栏常驻,无 Dock 图标
        "NSAppSleepDisabled": True,          # 退出 App Nap:常驻前端闲置后点击即时响应(引擎侧另由 beginActivity 保活)
        "LSMinimumSystemVersion": "14.0",
        "NSMicrophoneUsageDescription":
            "言壤用麦克风把你说的话实时转成文字、录入你的声纹；声音只在这台电脑上处理。",
        "NSRemovableVolumesUsageDescription":
            "言壤要读取录音笔或 U 盘里的录音，或把笔记存到外接磁盘。",
        "NSDocumentsFolderUsageDescription": "言壤要把文字笔记写进你选的文件夹。",
        "NSDesktopFolderUsageDescription": "言壤要把文字笔记写进你选的文件夹。",
        "NSHumanReadableCopyright": "© 2026 Zimin Zhao",
        "CFBundlePackageType": "APPL",
    },
)
