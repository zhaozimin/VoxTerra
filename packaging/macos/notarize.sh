#!/bin/bash
# ============================================================================
#  [INPUT]: 依赖 common.sh；build.sh 产出的已签名 dist/VoiceLog.app；Apple 公证凭据，二选一：
#           A) 钥匙串 profile(只需存一次)：xcrun notarytool store-credentials voicelog-notary \
#                --apple-id <AppleID> --team-id NNB86K8P8S --password <App 专用密码>
#           B) 环境变量：APPLE_ID=.. APPLE_PASSWORD=.. ./notarize.sh，会存成上面的 profile
#  [OUTPUT]: 公证并装订好的 dist/VoiceLog.app 与 dist/言壤-<版本>.dmg，断网也能验证
#  [POS]: 发布前的最后一道工序。任何一步没通过就停下，不会报完成
#  [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
# ============================================================================
set -euo pipefail
source "$(dirname "$0")/common.sh"
TEAM_ID="${TEAM_ID:-NNB86K8P8S}"
PROFILE="${NOTARY_PROFILE:-voicelog-notary}"
ZIP="$WORK/VoiceLog.zip"

[ -d "$APP" ] || die "没有找到 ${APP}，请先运行 build.sh"
BUILT="$(/usr/libexec/PlistBuddy -c "Print :CFBundleShortVersionString" "$APP/Contents/Info.plist")"
[ "$BUILT" = "$VER" ] || die "$APP 是 ${BUILT}，源码已是 ${VER}，请重新运行 build.sh"
[ -x "$APP/Contents/MacOS/YanRang" ] || die "$APP 里没有 SwiftUI 界面，请重新运行 build.sh"

if [ -n "${APPLE_ID:-}" ] && [ -n "${APPLE_PASSWORD:-}" ]; then
  xcrun notarytool store-credentials "$PROFILE" --apple-id "$APPLE_ID" --team-id "$TEAM_ID" --password "$APPLE_PASSWORD" >/dev/null
fi

# 公证没通过时，notarytool 可能照样以 0 退出，所以要看它给出的状态
submit() {
  local answer
  answer="$(xcrun notarytool submit "$1" --keychain-profile "$PROFILE" --wait --output-format json)"
  echo "$answer"
  [ "$(printf '%s' "$answer" | /usr/bin/plutil -extract status raw -o - -)" = "Accepted" ] || die "公证没有通过：$1"
}

echo "==> [1/3] 公证并装订应用"
mkdir -p "$WORK"
rm -f "$ZIP"
ditto -c -k --keepParent "$APP" "$ZIP"
submit "$ZIP"
rm -f "$ZIP"
xcrun stapler staple "$APP"

echo "==> [2/3] 用装订好的应用重做 DMG，公证并装订"
make_dmg "$APP" "$DMG"
submit "$DMG"
xcrun stapler staple "$DMG"

echo "==> [3/3] 验证"
xcrun stapler validate "$DMG"
spctl -a -vvv -t install "$DMG"
spctl -a -vvv "$APP"
echo "✅ 可以分发：${DMG}（$(du -h "$DMG" | cut -f1)）"
