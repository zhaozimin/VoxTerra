# mac/
> L2 | 父级: ../CLAUDE.md

言壤的 macOS 应用：SwiftUI 界面，拉起并看管 Python 侧的两种进程。运行于 macOS 14 以上、Apple 芯片。
界面不识别语音，也不写笔记。它读 `state.json` 与笔记，写 `commands/`，把离线的活交给离线进程。

```
Engine ── Bridge ──(state.json / commands/)── 实时引擎 ── 由 EngineLauncher 拉起
WorkshopEngine ── OfflineWorker ──(命令行)── 离线进程 ── 一条子命令一个进程
```

## 结构
- 全部代码在库 `YanRangUI`；可执行文件 `YanRang` 只有一句入口。Xcode 不能预览可执行 target，所以这样分。
- 图片由打包脚本平铺进 `Contents/Resources`，运行时经 `Bundle.main` 读取。
- 版本号取自应用包的 Info.plist，由打包脚本从 `../voicelog/engine.py` 写入。
- 主窗口隐藏系统标题栏，`TopNavBar` 贴顶铺满。导航居中于窗口，红绿灯与它同一中线。

测试：`swift test --package-path mac`。设 `YANRANG_SNAPSHOT_DIR` 时另把每一页存成 PNG。

## 成员清单
- `Package.swift`: 编译清单。库、可执行文件、测试三个 target。
- `bundle.sh`: 组装开发用的 `YanRang.app`，只有界面，引擎取自环境变量指定的源码。
- `.gitignore`: 编译产物的忽略规则。

### `Sources/YanRangApp/`
- `main.swift`: 进程入口。

### `Sources/YanRang/`
- `App.swift`: 应用外壳。生命周期、主窗口与一体顶栏、菜单栏入口、问题提示条、强更版本拦截层。`AppDelegate` 持有下面几个中枢对象并接管应用内更新重启。
- `Engine.swift`: 界面眼中的实时引擎。每秒读一次状态，把用户的动作变成命令。「到底在不在听」只在这里判定。
- `Bridge.swift`: 与实时引擎的两条单向通道，对面是 `voicelog/bridge.py`。
- `EngineLauncher.swift`: 看管实时引擎子进程。应用起它就起，意外退出再拉起，应用退出它收尾退出。
- `WorkshopEngine.swift`: 离线工坊与声纹名录的数据中枢。排队转写、说话人起名、登记声纹。
- `OfflineWorker.swift`: 调用离线进程的唯一方式。成功返回标准输出，失败给出能直接显示的原因。
- `RecordingInbox.swift`: 收件夹。把录音笔、U 盘里的新录音拷进来；还在里面的就是还没转写的。
- `SessionReader.swift`: 读 `.meta/` 里的会话档案，给出每天的离线转写概况。
- `NoteFolder.swift`: 界面读笔记的唯一入口。按天读、列出有笔记的日子、全文搜索。只读不写。
- `NativeMicRecorder.swift`: 登记声纹时的朗读采集，交出一份临时 WAV，用完即删。
- `Startup.swift`: 开机自启、静默启动、窗口与后台两种形态的切换。
- `SystemActions.swift`: 各页面共用的系统动作。打开网页、打开文件夹、打开系统设置、选文件夹。
- `HomeView.swift`: 首页。在不在听、新手两步引导、统计与配置、今天的记录。
- `HistoryView.swift`: 历史页。日历选日与全文搜索。
- `CalendarView.swift`: 月历。选中、今天、有记录的日子各有标记。
- `WorkshopView.swift`: 离线工坊页。导入录音、看进度、试听片段并给说话人起名。
- `ContactsVoiceView.swift`: 声纹名录页。我的声音与熟人的声音，现场录制与管理。
- `MicEnrollOverlay.swift`: 登记声纹时盖住窗口的朗读浮层。稿子、音量、进度。
- `SettingsView.swift`: 设置页。语言时区、模型下载、保存位置、关键词、参数、配置文件、启动七个标签。
- `ModelsTab.swift`: 设置页的模型下载标签。
- `AboutView.swift`: 关于页。版本与热补丁标识、热更新与应用内整包更新操作、产品介绍、作者链接。
- `TrayView.swift`: 菜单栏弹窗。状态与录音开关、模型与声纹、打开主窗口、退出。
- `Theme.swift`: 颜色令牌，随系统明暗切换。
- `Components.swift`: 共用小组件。卡片底座、可点元素的手型与悬停、状态点、统计块、配置行。
- `BrandIcon.swift`: 图标。品牌图标是矢量路径，应用图标读资源图片。
- `Resources/`: 图片。关于页彩色图标、托盘深色图标、菜单栏单色模板图。

### `Tests/YanRangUITests/`
- `Support.swift`: 测试底座。临时目录、假子进程、假引擎状态、内存偏好、约定样例。
- `ContractTests.swift`: 界面这一侧与 `tests/contract/` 样例一致。
- `EngineTests.swift`: 在不在听的判定，刚改的设置不被旧状态闪回，笔记变化的感知。
- `NoteFolderTests.swift`: 日期换算不受时区影响，记录行的识别，搜索。
- `RecordingInboxTests.swift`: 外接盘的录音不漏拷、不重拷、不留半截。
- `SubprocessTests.swift`: 离线进程的输出、错误、中止；实时引擎的重启、退避、接手与退出。
- `WorkshopEngineTests.swift`: 离线工坊的排队、中止、出错、退出后接着做、改名。
- `PagesTests.swift`: 每一页在没有数据、一切正常、出了问题三种状态下都画得出来；在历史页打字能搜到每一天的每一句。

[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
