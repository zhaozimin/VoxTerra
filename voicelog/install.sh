#!/bin/bash
# ============================================================================
#  [INPUT]: 依赖系统里 3.11 以上的 Python；同目录的 requirements.txt 与 constraints.txt；../launchd 的自启模板
#  [OUTPUT]: 虚拟环境 ~/voicelog-venv；~/Library/LaunchAgents 里的开机自启配置(写好，不启用)
#  [POS]: 从源码运行菜单栏版的安装脚本。成品应用不需要它
#  [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
# ============================================================================
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
VENV="$HOME/voicelog-venv"
PLIST="com.six.voicelog.menubar.plist"
AGENT="$HOME/Library/LaunchAgents/$PLIST"

echo "==> [1/3] 选择 Python（要 3.11 以上，优先 3.12；系统自带的 3.9 不行）"
PY=""
for cand in python3.12 python3.13 python3.11 python3; do
  if command -v "$cand" >/dev/null && "$cand" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    PY="$(command -v "$cand")"
    break
  fi
done
[ -n "$PY" ] || { echo "!! 没有找到 3.11 以上的 Python，先安装：brew install python@3.12" >&2; exit 1; }
echo "    ${PY}（$("$PY" --version)）"

echo "==> [2/3] 建虚拟环境并安装依赖（首次要下载约 1 GB）"
"$PY" -m venv "$VENV"
"$VENV/bin/python" -m pip install --upgrade pip
"$VENV/bin/python" -m pip install -r "$DIR/voicelog/requirements.txt"

echo "==> [3/3] 写好开机自启配置"
mkdir -p "$HOME/Library/LaunchAgents" "$DIR/voicelog/logs"     # 日志目录要先有，否则 launchd 的日志会悄悄丢掉
sed -e "s#__PYTHON__#$VENV/bin/python#g" \
    -e "s#__SCRIPT__#$DIR/voicelog/voicelog_menubar.py#g" \
    -e "s#__LOGDIR__#$DIR/voicelog/logs#g" \
    "$DIR/launchd/$PLIST.template" > "$AGENT"

cat <<EOF

装好了，还有两步要你自己做：

  ① 先手动运行一次，在系统弹窗里允许使用麦克风，对着麦克风说句话试试，然后按 Ctrl-C 退出：
       "$VENV/bin/python" "$DIR/voicelog/voicelog_menubar.py"

  ② 启用开机自启：
       launchctl load "$AGENT"

文字写到哪里，看 $DIR/voicelog/config.yaml 的 vault_path，也可以在菜单栏「保存位置」里改。
EOF
