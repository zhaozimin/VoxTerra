# packaging/
> L2 | 父级: ../CLAUDE.md

把源码变成可以下载安装的成品。macOS 在本机构建，签名证书在钥匙串里；Windows 由 GitHub Actions 构建，已停止维护。

macOS 成品是一个应用包，主入口是 SwiftUI 界面 `YanRang`，同一个包里的 `VoiceLog` 承担实时引擎与离线进程：
```
build.sh:    PyInstaller 打包引擎 → 嫁接 SwiftUI 界面 → 由内向外签名并校验 → 言壤-<版本>.dmg
notarize.sh: 公证应用 → 装订 → 重做 DMG → 公证 DMG → 装订 → 验证
```
应用包签名后只读。配置、模型、日志、声纹都写在 `~/Library/Application Support/VoiceLog`，由 `voicelog/storage.py` 决定位置。

## 成员清单

### `macos/`
- `build.sh`: 成品的唯一构建入口，一条命令做完四步。只覆盖 `dist/` 里的同名产物。
- `notarize.sh`: 公证与装订。看 Apple 给出的状态，没有通过就停下。
- `common.sh`: 以上两个脚本与 `mac/bundle.sh` 的公共底座。版本号、产物路径、嫁接、签名、制作 DMG。`DIST`、`WORK`、`DEV_ID` 可由环境变量改写。
- `VoiceLog.spec`: PyInstaller 配置。收集引擎代码与模型运行库，写 Info.plist 的机器名与权限说明。
- `entitlements.plist`: 强化运行时的豁免项。Python、torch、mlx 需要即时编译与加载第三方动态库，另含麦克风。
- `VoiceLog.icns`: 应用图标，由 `make_icon.py` 生成。
- `make_icon.py`: 把 `voicelog/assets/logo_src.png` 裁成圆角，生成各尺寸图标。
- `sign_update.py`: 离线 Ed25519 密钥生成、纯 Python 热补丁 zip 打包签名与官网 `manifest.json` 签名工具。

### `windows/`
- `VoiceLog-win.spec`: PyInstaller 配置，入口是 `voicelog/voicelog_win.py`。
- `installer.iss`: Inno Setup 脚本，产出单文件安装程序 `VoiceLog-Windows.exe`。
- `requirements-windows.txt`: Windows 版的 Python 依赖。
- `VoiceLog.ico`: 程序与安装器图标，由 `make_ico.py` 生成。
- `make_ico.py`: 与 `make_icon.py` 同源，输出 `.ico`。
- `PORT_PLAN.md`: 移植方案与两端共用代码的重构蓝图。

[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
