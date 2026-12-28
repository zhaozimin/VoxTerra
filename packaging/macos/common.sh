# ============================================================================
#  [INPUT]: 依赖 voicelog/engine.py 的 VERSION、mac/ 的 SwiftUI 源码、codesign / hdiutil；
#           环境变量 DIST、WORK 可把产物与中间文件改到别处，DEV_ID=- 时只做本机签名
#  [OUTPUT]: 对外提供 PROJ/DIST/WORK/APP/VER/DMG/DEV_ID 与 embed_swift / sign_app / make_dmg
#  [POS]: build.sh、notarize.sh 与 mac/bundle.sh 共用的底座，由它们 source。版本号只写在 engine.py 一处
#  [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
# ============================================================================
PACKAGING="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJ="$(cd "$PACKAGING/../.." && pwd)"
DIST="${DIST:-$PROJ/dist}"
WORK="${WORK:-$PROJ/build}"
APP="$DIST/VoiceLog.app"                         # 磁盘名是机器名，装进 DMG 时才叫「言壤」
DEV_ID="${DEV_ID:-Developer ID Application: Zimin Zhao (NNB86K8P8S)}"

die() { echo "!! $*" >&2; exit 1; }

VER="$(sed -nE 's/^VERSION = "([0-9.]+)"$/\1/p' "$PROJ/voicelog/engine.py")"
[ -n "$VER" ] || die "engine.py 里没有找到 VERSION"
# 离线版：设了 VOICELOG_BUNDLE_MODEL=<模型目录> 时，模型打进应用包
DMG="$DIST/言壤-$VER${VOICELOG_BUNDLE_MODEL:+-offline}.dmg"

# 编译 SwiftUI 并装进 ${1}。用法: embed_swift <应用包> <debug|release> <SwiftPM 的编译目录>
embed_swift() {
  local app="$1" exe="$1/Contents/MacOS/YanRang"
  local swiftpm=(--package-path "$PROJ/mac" --scratch-path "$3" -c "$2")
  swift build "${swiftpm[@]}" --product YanRang
  mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
  cp "$(swift build "${swiftpm[@]}" --show-bin-path)/YanRang" "$exe"
  # 界面代码静态链接在可执行文件里，只依赖系统自带的库；否则换一台电脑就打不开
  ! otool -L "$exe" | grep "@rpath" || die "YanRang 依赖了系统没有的动态库"
  # 图片平铺进 Resources，运行时经 Bundle.main 读取；缺图就停
  cp "$PROJ"/mac/Sources/YanRang/Resources/*.png "$app/Contents/Resources/"
}

# 苹果的时间戳服务偶尔不应答，等几秒再试，免得整次构建毁在这里
_sign() {
  local stamp=--timestamp try
  [ "$DEV_ID" != "-" ] || stamp=--timestamp=none
  for try in 1 2 3; do
    codesign --force "$stamp" -s "$DEV_ID" "$@" 2> >(grep -v "replacing existing signature" >&2) && return
    [ "$try" = 3 ] || sleep 5
  done
  return 1
}
export -f _sign
export DEV_ID

# 由内向外签名，然后严格校验。按内容而不是扩展名找二进制：torch 里有不带扩展名的可执行文件，漏一个公证就不通过。
# 主程序留到最后：签它等于签整个应用包，这时里面的二进制必须都已签好
sign_app() {
  local app="$1" entitlements="$PACKAGING/entitlements.plist" f
  python3 - "$app/Contents" <<'EOF_PY' | xargs -0 -n 40 -P 4 bash -c '_sign --options runtime "$@"' _
import pathlib, sys
MACHO = {b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"}
contents = pathlib.Path(sys.argv[1])
for f in contents.rglob("*"):
    if f.is_file() and not f.is_symlink() and f.parent != contents / "MacOS":
        with f.open("rb") as h:
            if h.read(4) in MACHO:
                sys.stdout.write(f"{f}\0")
EOF_PY
  find "$app/Contents" -name "*.framework" -type d -print0 | while IFS= read -r -d '' f; do _sign --options runtime "$f"; done
  for f in "$app/Contents/MacOS/VoiceLog" "$app/Contents/MacOS/YanRang" "$app"; do
    _sign --options runtime --entitlements "$entitlements" "$f"
  done
  codesign --verify --deep --strict "$app"
}

# 把应用包做成「拖进应用程序」的 DMG。用法: make_dmg <应用包> <DMG>
make_dmg() {
  local stage
  stage="$(mktemp -d)"
  cp -R "$1" "$stage/言壤.app"
  ln -s /Applications "$stage/Applications"
  rm -f "$2"
  hdiutil create -quiet -volname "言壤 $VER" -srcfolder "$stage" -format UDZO "$2"
  rm -rf "$stage"
  _sign "$2"
}
