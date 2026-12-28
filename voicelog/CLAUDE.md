# voicelog/
> L2 | 父级: ../CLAUDE.md

言壤的 Python 侧。一个可执行入口，两种进程：

- **实时引擎**把麦克风里的话逐句写进当天笔记。声音只在内存里，识别完即丢弃。
- **离线进程**把录音文件按说话人转写，并进同一份笔记。做完一件事就退出。

两个进程只共用数据目录：配置、模型、声纹名录、同一把笔记锁。
SwiftUI 界面在 `../mac/`。它经 `bridge.py` 与实时引擎往来，经命令行调用离线进程。

## 数据流
```
麦克风   → microphone → capture 切句 → recorder 三道门(时长 → 响度 → 声纹) → asr 识别 → text_polish 清洗 ┐
                                                                                                    ├→ day_note → 当天笔记
录音文件 → batch_worker → diarize(切人 → 认人 → asr 识别 → text_polish 清洗 → 与实时记录对时合并) ─────────┘
```

## 成员清单

### 入口与实时引擎
- `voicelog_menubar.py`: 可执行入口，PyInstaller 与 launchd 都从这里启动。按参数与环境变量选形态：离线进程、无界面引擎、菜单栏应用。
- `engine.py`: 一台实时引擎。把设置、录音、模型、笔记接在一起，执行界面的命令，每 2 秒写出状态。版本号 `VERSION` 的唯一出处。
- `bridge.py`: 引擎与 SwiftUI 界面的两条单向通道。`state.json` 由引擎写、界面读；`commands/` 由界面写、引擎取。
- `recorder.py`: 录音线程。听 → 切句 → 三道门 → 识别 → 落笔。注册本人声音也借它的麦克风。
- `microphone.py`: 开哪一支麦克风，断了怎么发现，系统换麦跟不跟。CoreAudio 的设备属性经 ctypes 直读。
- `capture.py`: 切句器。带时刻的声音块进，带开口时刻的整句出。
- `speaker.py`: 实时声纹门。用 ECAPA-TDNN 判定一句话是不是本人；模型缺失或没有注册时一律放行。
- `model_center.py`: 识别模型的下载、切换、删除，进度写进引擎状态。

### 两个进程共用
- `asr.py`: 识别的唯一入口。解析配置里的模型写法，按模型目录选 Whisper(MLX) 或 SenseVoice(ONNX)，不采用没听清的和念提示词的结果。
- `transcribe_sensevoice.py`: SenseVoice-Small 的下载、就绪判定与识别。
- `text_polish.py`: 识别结果的清洗。剪掉凭空写出的部分，再纠正错词与专名。
- `day_note.py`: 当天笔记的行格式与唯一写入口，持有跨进程的笔记锁。外置盘离线时写备用笔记，接回后并回。
- `settings.py`: 引擎正在使用的设置，即 `config.yaml` 在内存里的一份。关键词文本的解析与排版也在这里。
- `config_store.py`: `config.yaml` 的唯一读写口。只替换指定的顶层项，注释原样保留；文件写坏了退回上次可用的一份。
- `storage.py`: 落盘底座。文件放哪、原子写、跨进程锁、外置盘是否挂载。不认识业务格式。
- `model_fetch.py`: 模型下载器与就绪判定。从本项目的 GitHub Release 断点续传，解压后就位。
- `i18n.py`: 中英日文案，识别语言与 Whisper 提示词。界面语言与识别语言互不影响。

### 离线进程
- `batch_worker.py`: 命令行入口。转写录音、登记声纹、说话人改名与收起、校正录音时刻、下载分声模型。进度写进 `batch_state.json`。
- `diarize/`: 离线转写的领域包。切人、认人、对时、合并、写回。

### 菜单栏外壳
- `menubar_shell.py`: rumps 外壳。引擎状态画成菜单，点击变成引擎的命令。`app_flavor: full` 时另开主窗口。
- `main_window.py`: 菜单栏版的 Dock 主窗口。侧边栏与首页、历史、设置、关于四页。
- `enroll_ui.py`: 声纹注册窗。须知页之后是朗读页。
- `replace_ui.py`: 关键词编辑窗。
- `settings_ui.py`: 参数窗。单张参数卡由 `make_param_card` 制作，主窗口的设置页也用它。
- `ui_common.py`: 以上窗口的公共底座。模态窗基类、按钮回调桥、标签、前台策略计数。
- `update_check.py`: 查 GitHub 上最新的正式版并比较版本号（含数值相等判定）。只查不装。
- `auto_update.py`: 权限/App Translocation 预检、断点续传下载、SHA-256 与三关签名公证校验、双进程退出后原子替换与重启。
- `ed25519.py`: 纯 Python RFC 8032 Ed25519 签名与验签底座，零第三方依赖。
- `hot_patch.py`: 纯 Python 热更新补丁加载器（`sys.meta_path[0]` 内存验签加载 + 启动看门狗自动回滚）与运行时规则热更。
- `release_policy.py`: 远程版本策略控制面，拉取并验签双端官网 `manifest.json`，裁决强更/推荐更新/热补丁并缓存离线强更指令。
- `schema_guard.py`: 本地数据目录架构版本守卫，升级前自动备份迁移，阻断老版本写坏高架构数据。

### Windows
- `voicelog_win.py`: Windows 托盘版入口，自带一份采集、门控与写盘代码。已停止维护。
- `transcribe_fw.py`: faster-whisper 的封装，只供 `voicelog_win.py` 使用。

### 资源与说明
- `assets/`: 图标原件。`logo_src.png` 是彩色母版，`menubar.png` 是菜单栏单色图，`icon.png` 供 Windows 托盘使用。
- `config.example.yaml`: 配置模板。首次运行时复制成 `config.yaml`。
- `requirements.txt`: 需要哪些 Python 包，各作什么用。
- `constraints.txt`: 每个包的确切版本，含间接依赖。由 `requirements.txt` 引用。
- `install.sh`: 从源码安装菜单栏版的脚本。
- `README.md`: 从源码运行的说明。
- `claude_prompt.md`: 手动整理一天笔记时用的提示词。

从源码运行时，`config.yaml`、`models/`、`logs/` 生成在本目录，都不入库。

[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
