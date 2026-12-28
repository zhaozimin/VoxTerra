# -*- mode: python ; coding: utf-8 -*-
# ============================================================================
#  [INPUT]: 依赖 PyInstaller；入口 voicelog/voicelog_win.py；设了 VOICELOG_BUNDLE_MODEL 时把模型打进包里
#  [OUTPUT]: dist/VoiceLog/ —— faster-whisper 识别、pystray 托盘的 Windows 程序文件夹
#  [POS]: Windows 构建的第一步，由 .github/workflows 的两个工作流调用；下一步是 installer.iss
#  [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
# ============================================================================
import os
from PyInstaller.utils.hooks import collect_all, collect_submodules

SPEC_DIR = os.path.abspath(SPECPATH)                        # packaging/windows
PROJ = os.path.abspath(os.path.join(SPEC_DIR, "..", ".."))  # 仓库根
SRC = os.path.join(PROJ, "voicelog")

datas, binaries, hiddenimports = [], [], []
for pkg in ("faster_whisper", "ctranslate2", "silero_vad", "sounddevice",
            "speechbrain", "pystray", "PIL", "av"):
    try:
        d, b, h = collect_all(pkg)
        datas += d; binaries += b; hiddenimports += h
    except Exception:
        pass  # av 等个别包缺失不致命

datas += [
    (os.path.join(SRC, "assets"), "assets"),
    (os.path.join(SRC, "config.example.yaml"), "."),
]

# 离线版:VOICELOG_BUNDLE_MODEL=<模型目录> 时把模型打进包(运行时在 RES/models),零联网
_bundle_model = os.environ.get("VOICELOG_BUNDLE_MODEL")
if _bundle_model and os.path.isdir(_bundle_model):
    datas += [(_bundle_model, "models/whisper-ct2-turbo")]

# 动态/懒加载导入:静态分析抓不到,显式补
hiddenimports += [
    "pystray._win32",                  # pystray 的 Windows 后端(按平台动态选,必须点名)
    "speechbrain.inference.speaker",   # speaker.py 函数内懒导入
    "transcribe_fw", "speaker", "i18n",
]
hiddenimports += collect_submodules("speechbrain")

a = Analysis(
    [os.path.join(SRC, "voicelog_win.py")],
    pathex=[SRC],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["mlx", "mlx_whisper", "rumps", "AppKit", "Foundation", "objc",
              "PyObjCTools", "matplotlib", "PyQt5", "PyQt6", "PySide2", "PySide6",
              "IPython", "pytest", "notebook", "jupyter", "tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="VoiceLog",
          console=False, disable_windowed_traceback=False,
          icon=os.path.join(SPEC_DIR, "VoiceLog.ico"))
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="VoiceLog")
