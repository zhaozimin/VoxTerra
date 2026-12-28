#!/bin/bash
# ============================================================================
#  [INPUT]: 依赖 common.sh、VoiceLog.spec；venv 里的 PyInstaller；钥匙串里的 Developer ID 证书
#  [OUTPUT]: dist/VoiceLog.app(已签名) 与 dist/言壤-<版本>.dmg；只覆盖同名产物，不动 dist 里的其他文件
#  [POS]: macOS 成品的唯一构建入口：PyInstaller 打包引擎，嫁接 SwiftUI 界面，签名，打 DMG。公证另跑 notarize.sh
#  [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
# ============================================================================
set -euo pipefail
source "$(dirname "$0")/common.sh"
PY="${VENV:-$HOME/voicelog-venv}/bin/python"

echo "==> [1/4] PyInstaller 打包引擎 ${VER}（torch 与 mlx 都很大，需要几分钟）"
rm -rf "$DIST/VoiceLog" "$APP"
"$PY" -m PyInstaller --clean --noconfirm --log-level WARN --distpath "$DIST" --workpath "$WORK" "$PACKAGING/VoiceLog.spec"
[ -d "$APP" ] || die "没有生成 $APP"

echo "==> [2/4] 嫁接 SwiftUI 界面，由它拉起同包内的引擎"
embed_swift "$APP" release "$WORK/swift"
PLIST="$APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleExecutable YanRang" -c "Delete :LSUIElement" "$PLIST"

echo "==> [3/4] 签名并校验"
sign_app "$APP"

echo "==> [4/4] 打 DMG"
make_dmg "$APP" "$DMG"
echo "✅ ${DMG}（$(du -h "$DMG" | cut -f1)）。发布前还要跑 notarize.sh 公证"
