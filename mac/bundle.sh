#!/bin/bash
# 言壤 SwiftUI：SPM 编译 → 组装可运行的 .app bundle（无需 Xcode GUI）
set -e
cd "$(dirname "$0")"
CONFIG=${1:-debug}

echo "==> swift build ($CONFIG)"
swift build -c "$CONFIG"

APP="YanRang.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp ".build/$CONFIG/YanRang" "$APP/Contents/MacOS/YanRang"

# 动态库嵌入（type:.dynamic 编译产物；含 AppKit 符号，预览不需再弱链接）
mkdir -p "$APP/Contents/Frameworks"
DYLIB=$(find ".build/$CONFIG" -name "YanRangUI.dylib" -o -name "libYanRangUI.dylib" 2>/dev/null | head -1)
if [ -n "$DYLIB" ]; then
    cp "$DYLIB" "$APP/Contents/Frameworks/"
    # 把 dylib 的 install name 改为 @rpath，让可执行文件通过 rpath 找到它
    install_name_tool -id "@rpath/$(basename $DYLIB)" "$APP/Contents/Frameworks/$(basename $DYLIB)"
    install_name_tool -add_rpath "@executable_path/../Frameworks" "$APP/Contents/MacOS/YanRang" 2>/dev/null || true
fi
# 品牌 PNG 平铺进 Contents/Resources —— 运行期唯一真相源(Bundle.main)。不走 SPM 资源包/Bundle.module(分发即崩)。
cp Sources/YanRang/Resources/*.png "$APP/Contents/Resources/"
# Dock/Finder 应用图标:嵌入打包期生成的 .icns(CFBundleIconFile=AppIcon)
cp ../packaging/macos/VoiceLog.icns "$APP/Contents/Resources/AppIcon.icns"

cat > "$APP/Contents/Info.plist" <<'PLIST'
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
  <key>CFBundleShortVersionString</key><string>2.0</string>
  <key>CFBundleVersion</key><string>2.0</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>NSPrincipalClass</key><string>NSApplication</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSMicrophoneUsageDescription</key><string>言壤需要访问麦克风，用于在本机录制 15–20 秒声纹样本或实时转写语音；原始音频从不离开你的电脑。</string>
  <!-- 常驻菜单栏前端：退出 App Nap，闲置后首次点击不再卡顿(图标/窗口即时响应) -->
  <key>NSAppSleepDisabled</key><true/>
</dict>
</plist>
PLIST

echo "==> bundled $APP"
