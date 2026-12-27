# mac/ — 言壤 原生 SwiftUI 桌面端
> L2 | 父级: ../CLAUDE.md

V1 完整版的原生外壳：纯 SwiftUI 重写 UI，1:1 复刻 `desktop/`(已废弃的 Tauri 版) 的设计，
Python 引擎日后作 headless sidecar 接入（当前全 mock 数据）。SPM 编译 + 手工组装 .app，无需 Xcode GUI。

## 构建
config: SPM 双 target(Swift 5.9, macOS 14+)——**库 `YanRangUI`(全部 UI/引擎, 路径 `Sources/YanRang`) + 极薄可执行 `YanRang`(路径 `Sources/YanRangApp`, 仅 main.swift)**；Resources 用 `exclude` 不走 SPM
为何拆分: Xcode SwiftUI 实时预览(右侧画布)对**可执行 target**会报 `ENABLE_DEBUG_DYLIB`；代码沉到**库 target**后, 各文件已有的 `#Preview` 即可渲染(仅页面内容, 不含 NSWindow 工具栏/红绿灯/窗口圆角——那些只能 ⌘R 真窗口看)
入口: `YanRangApp` 留在库里(public, 去掉 @main)；`Sources/YanRangApp/main.swift` 一句 `YanRangApp.main()` 作进程入口
bundle.sh: `swift build` → 组装 `YanRang.app`(拷可执行 + **平铺 Resources/*.png 进 Contents/Resources** + 写 Info.plist)
资源加载: 用 `Bundle.main`(=Contents/Resources)而非 `Bundle.module`——后者在手工组装的 .app 里解析不到(分发即崩/图标空白)

## 成员清单
Package.swift: SPM 清单，声明库 `YanRangUI` + 可执行 `YanRang` 双 target 与 Resources `exclude`
bundle.sh: 编译并组装可运行 .app；把 Resources/*.png 平铺进 Contents/Resources 供 Bundle.main 读取；嵌入 `../packaging/macos/VoiceLog.icns` 作 Dock/Finder 应用图标(CFBundleIconFile=AppIcon)；Info.plist 写 `NSMicrophoneUsageDescription` 与 `NSAppSleepDisabled=YES`(放行原生麦克风声纹采集并退出 App Nap)
Sources/YanRangApp/main.swift: 进程入口，`import YanRangUI` + `YanRangApp.main()`(代码全在库里以放行预览)

### Sources/YanRang/（= 库 YanRangUI 源码）
Theme.swift: 设计令牌，Figma 精确 hex + NSColor 动态明暗提供器，1:1 对齐 index.css :root/.dark
BrandIcon.swift: SVG path→SwiftUI Path 解析器(含圆弧采样) + GitHub/Obsidian/X/ZZM 正轴巨棱 S1-双Z顶M 矢量路径(Brand.zzm) + 极简黑白星图折线(StarMapIcon) + logo 资源加载
CalendarView.swift: 自定义月历(年/月下拉、红底选中、今日描红、记录红点)，复刻 shadcn calendar
Components.swift: card() 卡片底座 + clickable()(可点元素统一手型指针·Tahoe pointerStyle) + BreathingDot 呼吸灯 + StatTile + ConfigRow
App.swift: public YanRangApp(被 main.swift 启动) + 全宽一体顶栏 TopNavBar(64pt 贴顶留足 14pt 上沿呼吸感，ZStack 保证六页导航 Segmented 永远锁定在窗口正中央 + 左 BrandTitle + 右 StatusPill 对齐 20pt 左右网格线 + WindowDragArea 空白拖拽) + WindowConfigurator(标题栏收敛至左侧 84pt 红绿灯区并垂直居中对齐顶栏中线、隐藏系统装饰底纹、防离屏) + 注入 Engine/WorkshopEngine + 注册两段式浮层(EnrollConfirmSheet/EnrollOverlay) + 统一麦克风注册浮层 MicEnrollOverlay(一录双通 CAM++ 与 ECAPA) + MenuBarExtra 托盘 + EngineLauncher + AppDelegate
Startup.swift: 开机自启 + 静默启动(纯前端 App 行为,不入引擎 config)。开机自启=系统登录项 SMAppService.mainApp(系统自持久化);静默启动=UserDefaults(launchSilently),启动时进「后台形态」.accessory(无 Dock+关主窗,引擎照常后台记录);「打开主窗口」统一回「前台形态」.regular(幂等,不破坏非静默用户现有行为)
Engine.swift: UI↔引擎契约(@MainActor ObservableObject)，Phase1 mock，Phase2 换读/写 sidecar；内含全局 ymdKey(公历钉死)供三处共用 + 本地模型 models[ModelItem]/下载·取消(cancelModel)·切换·删除 + 声纹注册(enrollVoice/cancelEnroll + enrolling/进度回显)。**「归属保护」统一消除"乐观写被陈旧轮询闪回"**:pendingSettings/echo(语言时区)、pendingDownloads(下载卡,且守护期不用全局 pct 残值→防闪 100%)、pendingModelName(切换"使用中"不横跳)、pendingMuted/pendingSpeakerOn(暂停/声纹门)、pendingEnrollUntil(注册用带超时宽限,防瞬间失败时浮层永驻);modelNote 显下载中断/取消反馈。**性能命脉:reloadState 全字段 diff 赋值(值不变不 publish)+笔记/模型仅相关态变化时重读+LogLine 稳定 id → 杜绝每秒全树重绘(静止 CPU 归零)**
HomeView.swift: 首页(状态英雄区 + 新手两步引导卡(未设保存位置或未下模型时呈现，完成后自动隐藏) + 统计/配置 + 今日实时流，时间列适配 HH:MM:SS)
HistoryView.swift: 历史(搜索置顶 + 左大日历右内容卡 + 全历史搜索，时间列适配 HH:MM:SS，记录按最新在上倒序显示)
WorkshopEngine.swift: 离线工坊与声纹名录数据中枢(统一 resolveWorkerCommand：打包版直接调同包内 `Contents/MacOS/VoiceLog --batch-worker` 零外部依赖、开发态回退 venv + 相对路径脚本；经 NativeMicRecorder 原生采集声纹并双通实时与离线、轮询 batch_state.json、读取 .meta session.json、AVAudioPlayer 播放 3 秒代表切片、监听 NSWorkspace.didMountNotification 实现 U 盘绑定自动拷贝开跑)
NativeMicRecorder.swift: 原生 AVAudioEngine 16kHz 单声道有效人声采集器(实时 dBFS 电平回调 + 临时 WAV 交付提取后即删，彻底规避 PortAudio 阻塞死锁与子进程 TCC 崩溃)
WorkshopView.swift: 离线工坊页(小白极简主区：导入录音转文字拖拽/选文件 + 实时进度条 + 说话人 3 秒试听命名；U 盘自动导入与校时/删源开关默认折叠收纳在进阶设置中)
ContactsVoiceView.swift: 声纹名录页(我的声音 20 秒麦克风一键录制 + 常交流联系人现场 15 秒录制与管理)
SettingsView.swift: 设置(保留 7 项胶囊标签：语言时区/模型下载/保存位置/关键词/参数/配置文件/启动)；模型下载页并排主推「标准推荐 Whisper Turbo」与「轻量快速 SenseVoice」双卡 + 离线多人分声组件行 + 折叠「更多模型档位(Small/Base/Tiny)」；参数页已去重移除重复声纹注册按钮，改为实时声纹门开关 + 一键跳「声纹名录」；关键词页支持「单写专有名称作关键词」与「错词 = 正词」双轨混用并用 `KeywordsEditor` 根治切页卡死
AboutView.swift: 关于(真 App logo + 介绍 + 作者五链接：作者主页配 Brand.zzm/Obsidian 资料库 obsidian.zhaozimin.cn/课程网站 edu.zhaozimin.cn 配极简黑白 StarMapIcon/GitHub/X)
TrayView.swift: 菜单栏弹窗——Quiet Dark 卡片化(系统 MenuBarExtra(.window) 即玻璃面板,内铺前景 5% 叠层圆角卡,禁双层面板)。摘要卡(黑底 App logo Asset.logoDark+言壤+版本号同行+录音中/已暂停+自绘绿轨道开关 QuietSwitch)/状态卡(本地模型·声纹 绿点在线/橙点缺失)/打开主窗口卡(经 Startup.enterForeground 回前台形态)/链接卡(作者四链接转中性:作者主页 Brand.zzm+Obsidian obsidian.zhaozimin.cn+课程网站 StarMapIcon+GitHub 矢量,单绿铁律)/退出红卡。内含 QuietSwitch/OpenMainCard/QuitCard/LinkRow 私有组件 + quietCard/actionCardBackground 卡片底座
Resources/: AppLogo.png(关于页彩色 logo,3D 麦克风+无限符号 深色 squircle) + AppLogoDark.png(托盘摘要卡 logo,3D 母版裁满铺,深角融入暗卡) + TrayIcon.png(菜单栏单色模板图标,166:120,isTemplate,**保持原样未改**)

## 设计要点（为何这样）
- 隐藏系统标题栏(.hiddenTitleBar) + `TopNavBar` 贴顶铺满(`.ignoresSafeArea(.container, edges: .top)`)：`64pt` 顶栏高度提供 14pt 上沿呼吸空间，`ZStack` 使六页导航胶囊严格居中于整个窗口中轴，`WindowConfigurator` 将红绿灯垂直居中到同一水平线并把系统标题栏收窄至左侧 84pt，彻底消除 `NSToolbar` 右偏、溢出 `>>` 与热区裁剪
- 颜色用 NSColor 动态提供器：组件零判断自动明暗，且精确还原 Figma hex(系统语义色还原不准)
- 日历自建而非 DatePicker：原生控件无法放大/标红点/精确控制选中今日配色
- 品牌图标走 SVG 路径矢量渲染：任意尺寸清晰、可染色，免外部依赖与位图

法则: 成员完整·一行一文件·父级链接·技术词前置

[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
