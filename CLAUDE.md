# 言壤（VoiceLog）— 本地实时语音日志，macOS 应用
引擎 Python 3.12 + mlx-whisper / SenseVoice(sherpa-onnx) + Silero VAD + SpeechBrain ECAPA · 分人 Pyannote 3.0 + CAM++ · 界面 Swift 5.9 + SwiftUI · 运行于 macOS 14 以上、Apple 芯片

把说的话实时写进当天的 Markdown 笔记，也把录音文件按说话人转写进同一份笔记。识别全部在本机完成。
实时的声音不写盘，文字不上传。转写录音文件时，为每个说话人留几段 6 秒以内的试听片段，存在笔记旁的 `.meta/clips/`。

<branding>
中文品牌名「言壤」，英文 VoiceLog。二者分工：
  显示名(用户所见) = 言壤 —— i18n 的 app_name(zh)、CFBundleName/CFBundleDisplayName、DMG 卷名、装进「应用程序」的 言壤.app。
  机器名(稳定不变) = VoiceLog —— 构建出的 .app、发布资产名、引擎可执行名、
    bundle id `com.zhaozimin.voicelog`、数据目录 `~/Library/Application Support/VoiceLog`。
老用户的数据与麦克风授权都认机器名。改名只动显示名；机器名由 `tests/test_repo.py` 锁定。
</branding>

<directory>
voicelog/  - Python 侧：实时引擎、离线进程、菜单栏外壳（2 个子目录：diarize/ 离线转写，assets/ 图标原件）
mac/       - SwiftUI 界面，成品的主入口；拉起并看管 Python 侧的进程
tests/     - Python 与仓库结构的测试；contract/ 是两种语言共同遵守的数据样例
packaging/ - 构建安装包：macos/ 打包、签名、公证；windows/ 已停止维护
launchd/   - 从源码运行时的开机自启模板
.github/   - GitHub Actions：代码门禁，Windows 构建
docs/      - README 插图与方案文档
</directory>

<config>
README.md    - 产品说明、下载与配置
CHANGELOG.md - 变更日志（小改 +0.1，大改 +1.0）
LICENSE      - MIT 许可证
ruff.toml    - Python 代码检查的规则
.gitignore   - 不入库的内容：个人配置、语音笔记、模型、构建产物
</config>

<runtime>
成品的数据目录 `~/Library/Application Support/VoiceLog`：
  config.yaml · models/ · logs/ · state.json · commands/ · voiceprints.sqlite · patches/ · update_policy.json · runtime_rules.json · data_schema.json · 离线进度与断点 · 进程锁
从源码运行：虚拟环境 `~/voicelog-venv`；config.yaml、models/、logs/ 改放 `voicelog/`，其余仍在数据目录
声纹：实时引擎的本人声纹 `~/voicelog-models/speaker_profile.npy`；离线转写的名录 voiceprints.sqlite
笔记：config.yaml 的 vault_path 下每天一份 `YYYY-MM-DD.md`，离线档案在其旁的 `.meta/`；外置盘离线时写 `~/voicelog-fallback`
VOICELOG_DATA_DIR 把整个数据目录改到别处，测试与演练都用它
</runtime>

<release>
1. 版本号：只改 `voicelog/engine.py` 的 VERSION。应用包、DMG、界面都由它生成。
2. 记账：`CHANGELOG.md` 顶部加一条，写明病根与修法。
3. 文档：改到哪层，同步哪层的 CLAUDE.md。
4. 推送：`git push origin main`，打 `vX.Y.0` 标签并推送。
5. 构建：`packaging/macos/build.sh` → `dist/言壤-<版本>.dmg`。
6. 公证：`packaging/macos/notarize.sh`。开发者协议须在有效期内，否则 Apple 返回 403。
7. 发布：DMG 改名为 `VoiceLog-macOS.dmg`，挂到标签对应的 Release，设为 Latest，不勾选 prerelease。
8. 自检：旧应用改名备份，装新版，看 `state.json` 的 version 与 heartbeat。
正式版都经过公证。官网下载链接固定为 `releases/latest/download/VoiceLog-macOS.dmg`，它只认 Latest。
模型文件挂在 `models` 标签的 Release 上，与应用版本无关。Windows 已停止维护，不随版本发布。
</release>

法则: 极简·稳定·导航·版本精确。音频即用即弃，单向数据流，门控便宜的先拦。

[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
