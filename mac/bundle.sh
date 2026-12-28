#!/bin/bash
# ============================================================================
#  [INPUT]: 依赖 ../packaging/macos/common.sh 的 embed_swift 与版本号、VoiceLog.icns
#  [OUTPUT]: mac/YanRang.app，只有界面、没有内嵌引擎；用法 bundle.sh [debug|release]
#  [POS]: 开发时看界面用。引擎取自环境变量 VOICELOG_PYTHON 与 VOICELOG_ENGINE；成品由 packaging/macos/build.sh 构建
#  [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
# ============================================================================
set -euo pipefail
source "$(dirname "$0")/../packaging/macos/common.sh"
BUNDLE="$PROJ/mac/YanRang.app"

rm -rf "$BUNDLE"
embed_swift "$BUNDLE" "${1:-debug}" "$PROJ/mac/.build"
cp "$PACKAGING/VoiceLog.icns" "$BUNDLE/Contents/Resources/AppIcon.icns"
cat > "$BUNDLE/Contents/Info.plist" <<EOF_PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>言壤</string>
  <key>CFBundleDisplayName</key><string>言壤</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundleExecutable</key><string>YanRang</string>
  <key>CFBundleIdentifier</key><string>com.zhaozimin.voicelog.swift</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$VER</string>
  <key>CFBundleVersion</key><string>$VER</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>NSPrincipalClass</key><string>NSApplication</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSMicrophoneUsageDescription</key><string>言壤用麦克风把你说的话实时转成文字、录入你的声纹；声音只在这台电脑上处理。</string>
  <key>NSRemovableVolumesUsageDescription</key><string>言壤要读取录音笔或 U 盘里的录音，或把笔记存到外接磁盘。</string>
  <!-- 常驻菜单栏：退出 App Nap，闲置后点击立即有反应 -->
  <key>NSAppSleepDisabled</key><true/>
</dict>
</plist>
EOF_PLIST
codesign --force --deep -s - "$BUNDLE"
echo "==> $BUNDLE"
