import SwiftUI
import AppKit

/*
 * [INPUT]: 依赖 Engine、WorkshopEngine、各页面 View、Color 令牌、Asset.trayIcon
 * [OUTPUT]: 对外 public YanRangApp(由 Sources/YanRangApp/main.swift 启动)、全宽顶栏 TopNavBar(ZStack 绝对居中六页导航 Segmented + 左 BrandTitle + 右 StatusPill + WindowDragArea)、WindowConfigurator(红绿灯垂直对齐顶栏中线/防离屏)、声纹注册浮层 EnrollConfirmSheet/EnrollOverlay/MicEnrollOverlay、EngineLauncher(拉起 sidecar 引擎)、AppDelegate(关窗隐藏托盘/退出停引擎/静默启动)
 * [POS]: YanRangUI 库的外壳层，承载主窗口全宽一体顶栏与托盘入口；入口下沉到库以放行 SwiftUI 预览
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

// @main 不在此处：代码沉到库 target(YanRangUI) 以放行预览，启动改由可执行 target 的 main.swift 调 YanRangApp.main()。
public struct YanRangApp: App {
    public init() {}
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    @StateObject private var engine = Engine()
    @StateObject private var workshop = WorkshopEngine()

    public var body: some Scene {
        // 主窗口：标题设空(根治切页时系统重画出第二个「言壤」的竞态——无文字可渲染)；
        // 原生统一工具栏 → 红绿灯与工具栏项同行；隐藏工具栏背景/分割线 + 窗口底色=页面底色 → 上下一体。
        // app 菜单名由 Info.plist 的 CFBundleName=言壤 提供，不受影响。
        Window("", id: "main") {
            RootView()
                .environmentObject(engine)
                .environmentObject(workshop)
        }
        .windowStyle(.hiddenTitleBar)   // 隐藏系统标题栏 + TopNavBar 铺至窗口最顶(ignoresSafeArea)，彻底掌控绝对居中与热区
        .defaultSize(width: 1100, height: 750)

        // 菜单栏托盘：真 logo(模板图标) + 自定义弹窗(文字可彩色)
        MenuBarExtra {
            TrayView().environmentObject(engine)
        } label: {
            Image(nsImage: Asset.trayIcon)
        }
        .menuBarExtraStyle(.window)
    }
}

// ============================================================================
//  EngineLauncher —— 把 Python headless 引擎作为 sidecar 拉起/停掉
//  开发：读 env VOICELOG_PYTHON + VOICELOG_ENGINE；打包：用 bundle 内嵌 sidecar(Phase 3C)。
//  拉起前先看 state.json 心跳——已有引擎在跑(菜单栏/launchd/残留)则不重复拉起(防双开抢麦/双写)。
// ============================================================================
final class EngineLauncher {
    private var process: Process?

    private var bridge: URL {
        if let env = ProcessInfo.processInfo.environment["VOICELOG_DATA_DIR"], !env.isEmpty {
            return URL(fileURLWithPath: (env as NSString).expandingTildeInPath)
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/VoiceLog")
    }

    private var engineAlreadyRunning: Bool {
        let url = bridge.appendingPathComponent("state.json")
        guard let d = try? Data(contentsOf: url),
              let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
              let hb = o["heartbeat"] as? Double else { return false }
        return Date().timeIntervalSince1970 - hb < 6
    }

    func start() {
        guard process?.isRunning != true else { return }
        guard !engineAlreadyRunning else { return }       // 已有引擎在跑 → 不重复拉起
        let env = ProcessInfo.processInfo.environment
        let exe: String
        var args: [String] = []
        // 打包：同一 .app 内嵌的 PyInstaller 引擎(Contents/MacOS/VoiceLog)；headless 由下方 env 触发。
        let bundled = Bundle.main.bundleURL.appendingPathComponent("Contents/MacOS/VoiceLog").path
        if FileManager.default.isExecutableFile(atPath: bundled) {
            exe = bundled
        } else if let py = env["VOICELOG_PYTHON"], let script = env["VOICELOG_ENGINE"] {
            exe = py; args = [script]                      // 开发：venv python + 源码引擎
        } else {
            NSLog("EngineLauncher: 无内嵌 sidecar 且未设 VOICELOG_PYTHON/VOICELOG_ENGINE，跳过拉起")
            return
        }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: exe)
        p.arguments = args
        var e = env
        e["VOICELOG_HEADLESS"] = "1"
        p.environment = e
        do { try p.run(); process = p }
        catch { NSLog("EngineLauncher 启动失败: \(error)") }
    }

    func stop() {
        if process?.isRunning == true { process?.terminate() }
        process = nil
    }
}

// ============================================================================
//  AppDelegate —— 关窗=隐藏到托盘(不退出) + 启动拉起引擎 + 退出停引擎
// ============================================================================
final class AppDelegate: NSObject, NSApplicationDelegate {
    let launcher = EngineLauncher()

    func applicationDidFinishLaunching(_ note: Notification) {
        let env = ProcessInfo.processInfo.environment
        let forceShow = env["YANRANG_FORCE_SHOW"] == "1" || !(env["YANRANG_INITIAL_PAGE"] ?? "").isEmpty
        if Startup.silent && !forceShow { Startup.enterBackground() }   // 静默启动:无 Dock + 关主窗,仅菜单栏后台记录
        launcher.start()                                                // App 起 → 引擎起(若尚无引擎在跑)
    }
    // 关最后一个窗口不退出 → App 留在菜单栏(隐藏到托盘)，从 TrayView「打开主窗口」重开
    func applicationShouldTerminateAfterLastWindowClosed(_ s: NSApplication) -> Bool { false }
    func applicationWillTerminate(_ note: Notification) {
        launcher.stop()                                   // App 退 → 引擎随之停
    }
}

// ============================================================================
//  六个页面（新增：离线工坊 + 声纹名录）
// ============================================================================
enum Page: CaseIterable, Identifiable {
    case home, history, workshop, contacts, settings, about
    var id: Self { self }
    var title: String {
        switch self {
        case .home: "首页"
        case .history: "历史"
        case .workshop: "离线工坊"
        case .contacts: "声纹名录"
        case .settings: "设置"
        case .about: "关于"
        }
    }
    var icon: String {
        switch self {
        case .home: "house"
        case .history: "calendar"
        case .workshop: "waveform.and.person.filled"
        case .contacts: "person.2"
        case .settings: "gearshape"
        case .about: "info.circle"
        }
    }
}

struct RootView: View {
    @EnvironmentObject var engine: Engine
    @EnvironmentObject var workshop: WorkshopEngine
    // 支持通过环境变量 YANRANG_INITIAL_PAGE=workshop 启动直达离线工坊，默认进首页
    @State private var page: Page = {
        switch ProcessInfo.processInfo.environment["YANRANG_INITIAL_PAGE"] {
        case "history": return .history
        case "workshop": return .workshop
        case "contacts": return .contacts
        case "settings": return .settings
        case "about": return .about
        default: return .home
        }
    }()
    @State private var settingsTab: SettingsTab = {
        switch ProcessInfo.processInfo.environment["YANRANG_SETTINGS_TAB"] {
        case "models": return .models
        case "path": return .path
        case "params": return .params
        default: return .lang
        }
    }()

    var body: some View {
        // 全宽顶栏直接贴顶(y=0..48pt)：红绿灯下移对齐同一水平中线，六页胶囊用 ZStack 锁定在整个窗口正中央。
        VStack(spacing: 0) {
            TopNavBar(page: $page)
            content
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .background(Color.appBg)
        .ignoresSafeArea(.container, edges: .top)
        .frame(minWidth: 1020, minHeight: 680)
        .background(WindowConfigurator())
        .overlay { if engine.enrollConfirming { EnrollConfirmSheet() } }
        .overlay { if engine.enrolling { EnrollOverlay() } }
        .overlay { if workshop.micEnrolling { MicEnrollOverlay() } }
        .onAppear { workshop.attachVault(engine.vault) }
        .onChange(of: engine.vault) { _, v in workshop.attachVault(v) }
    }

    @ViewBuilder private var content: some View {
        switch page {
        case .home: HomeView(page: $page, settingsTab: $settingsTab)
        case .history: HistoryView()
        case .workshop: WorkshopView(page: $page, settingsTab: $settingsTab)
        case .contacts: ContactsVoiceView()
        case .settings: SettingsView(page: $page, tab: $settingsTab)
        case .about: AboutView()
        }
    }
}

/// 顶栏高度（64pt：顶栏胶囊距窗口上沿留足 14pt 呼吸空间，红绿灯 / 言壤 v2.0 / 居中导航胶囊 / 运行状态丸共 y = 32pt 水平中线）
private let kTopBarHeight: CGFloat = 64

// 全宽一体顶栏：底层空白可拖拽窗口，中层左右品牌+状态丸（左右均与下方内容卡 20pt 网格线对齐），顶层六页胶囊全窗绝对居中。
private struct TopNavBar: View {
    @Binding var page: Page

    var body: some View {
        ZStack {
            WindowDragArea()
            HStack(spacing: 0) {
                BrandTitle()
                    .padding(.leading, 90)   // 20pt 左边距 + 54pt 三颗红绿灯 + 16pt 呼吸间距
                Spacer(minLength: 12)
                StatusPill()
                    .padding(.trailing, 20)  // 与下方内容卡 20pt 右边距垂直对齐
            }
            // ZStack 绝对居中：无论左右宽度是否对称，导航胶囊中心永远等于整个窗口的水平中线
            Segmented(page: $page)
        }
        .frame(maxWidth: .infinity)
        .frame(height: kTopBarHeight)
        .background(Color.appBg)
    }
}

// 顶栏空白区域拖拽窗口（按钮区域位于上层，点击优先命中按钮不冲突）
private struct WindowDragArea: NSViewRepresentable {
    func makeNSView(context: Context) -> NSView { DragView() }
    func updateNSView(_ v: NSView, context: Context) {}

    private final class DragView: NSView {
        override func mouseDown(with event: NSEvent) {
            window?.performDrag(with: event)
        }
    }
}

// 配置窗口：①底色=appBg 消接缝 ②清空系统标题 ③把红绿灯垂直居中到标题栏中线。
// 居中需在布局完成后做，且监听 resize 重做，防止被 AppKit 复位。
private struct WindowConfigurator: NSViewRepresentable {
    func makeCoordinator() -> Coordinator { Coordinator() }
    func makeNSView(context: Context) -> NSView {
        let v = NSView()
        DispatchQueue.main.async { context.coordinator.attach(v.window) }
        return v
    }
    func updateNSView(_ v: NSView, context: Context) {
        DispatchQueue.main.async { context.coordinator.attach(v.window) }
    }

    final class Coordinator {
        private weak var window: NSWindow?
        private var observer: NSObjectProtocol?

        func attach(_ w: NSWindow?) {
            guard let w else { return }
            harden(w)                 // 每次更新都做(幂等)：防 SwiftUI 切页时把标题复位成「言壤」
            ensureOnScreen(w)         // 防窗口被恢复到屏幕外坐标(换更小显示器/外接屏断开)→ 进程在跑却看不见
            centerTrafficLights()
            guard w !== window else { return }   // —— 以下仅在窗口首次出现/被更换时做一次 ——
            if let o = observer { NotificationCenter.default.removeObserver(o); observer = nil }
            window = w
            observer = NotificationCenter.default.addObserver(    // 重绑到新窗口(旧窗口关闭→托盘重开会换实例)
                forName: NSWindow.didResizeNotification, object: w, queue: .main
            ) { [weak self] _ in self?.centerTrafficLights() }
            // 布局/坐标恢复可能晚于此刻完成 → 多次延迟补做(每窗口仅排一次，避免每次刷新无谓堆积)
            for d in [0.05, 0.2, 0.5, 1.0] {
                DispatchQueue.main.asyncAfter(deadline: .now() + d) { [weak self] in
                    guard let self, let w = self.window else { return }
                    self.centerTrafficLights(); self.ensureOnScreen(w)
                }
            }
        }

        // 窗口整体落在所有屏幕可见区之外时居中拉回，杜绝"打开却看不见"。
        private func ensureOnScreen(_ w: NSWindow) {
            guard !NSScreen.screens.contains(where: { $0.visibleFrame.intersects(w.frame) }) else { return }
            w.center()
        }

        // 幂等窗口外观:仅在偏离目标值时才写——杜绝每个 display cycle 无谓重设触发 layout 死循环(持续烧 CPU)。
        // (原版每帧无条件重设 title/底色 → 标记窗口 needsLayout → display cycle 再 layout → 再 attach→harden → 自激振荡)
        private func harden(_ w: NSWindow) {
            if w.titleVisibility != .hidden { w.titleVisibility = .hidden }
            if w.title != "" { w.title = "" }
            if !w.titlebarAppearsTransparent { w.titlebarAppearsTransparent = true }
            let bg = w.effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
                ? Coordinator.darkBg : Coordinator.lightBg
            if w.backgroundColor != bg { w.backgroundColor = bg }
        }
        private static let darkBg = NSColor(hex: "0a0a0a")   // 静态明暗底色,非 appearance-dependent
        private static let lightBg = NSColor(hex: "fafafa")

        deinit { if let o = observer { NotificationCenter.default.removeObserver(o) } }

        private func centerTrafficLights() {
            guard let w = window else { return }
            guard let closeBtn = w.standardWindowButton(.closeButton),
                  let titlebarView = closeBtn.superview,
                  let titlebarContainer = titlebarView.superview,
                  let themeFrame = titlebarContainer.superview else { return }

            // 将系统标题栏容器高度扩展至 kTopBarHeight(64pt)、宽度收敛到红绿灯区域(84pt)：
            // ① 红绿灯完整落在父容器内且垂直居中于顶栏中线；② 右侧 84..width 完全让位给 TopNavBar，永不拦截导航按钮点击。
            let topY = themeFrame.bounds.height - kTopBarHeight
            let boxW: CGFloat = 84
            if abs(titlebarContainer.frame.height - kTopBarHeight) > 0.5
                || abs(titlebarContainer.frame.origin.y - topY) > 0.5
                || abs(titlebarContainer.frame.width - boxW) > 0.5 {
                titlebarContainer.frame = NSRect(x: 0, y: topY, width: boxW, height: kTopBarHeight)
                titlebarView.frame = titlebarContainer.bounds
            }

            // 隐藏系统标题栏容器内除三颗红绿灯以外的装饰/底纹子视图，消除左上角系统发丝线痕迹
            let buttons: Set<NSView> = Set(
                [NSWindow.ButtonType.closeButton, .miniaturizeButton, .zoomButton].compactMap { w.standardWindowButton($0) }
            )
            for sub in titlebarView.subviews where !buttons.contains(sub) && !sub.isHidden {
                sub.isHidden = true
            }
            for sub in titlebarContainer.subviews where sub !== titlebarView && !sub.isHidden {
                sub.isHidden = true
            }

            // 红绿灯垂直居中到 kTopBarHeight / 2，左侧 20pt 与下方内容卡垂直网格线对齐
            let types: [NSWindow.ButtonType] = [.closeButton, .miniaturizeButton, .zoomButton]
            let startX: CGFloat = 20
            let spacing: CGFloat = 20
            for (idx, type) in types.enumerated() {
                guard let b = w.standardWindowButton(type) else { continue }
                let targetY = round((titlebarView.bounds.height - b.frame.height) / 2)
                let targetX = startX + CGFloat(idx) * spacing
                if abs(b.frame.origin.y - targetY) > 0.5 || abs(b.frame.origin.x - targetX) > 0.5 {
                    b.setFrameOrigin(NSPoint(x: targetX, y: targetY))
                }
            }
        }
    }
}

// 品牌：言壤. + 版本（工具栏左侧，紧随红绿灯）
private struct BrandTitle: View {
    @EnvironmentObject var engine: Engine
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 0) {
            Text("言壤").font(.system(size: 17, weight: .semibold))
            Text(".").font(.system(size: 17, weight: .semibold)).foregroundStyle(Color.brand)
            Text("v\(engine.version)").font(.system(size: 13))
                .foregroundStyle(Color.textTertiary).padding(.leading, 5)
        }
        .fixedSize()
    }
}

// 分段导航胶囊（bg/sunken 容器 + 选中 bg/surface + 阴影）
private struct Segmented: View {
    @Binding var page: Page
    var body: some View {
        HStack(spacing: 2) {
            ForEach(Page.allCases) { p in SegItem(p: p, page: $page) }
        }
        .padding(3)
        .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(Color.sunken))
        .fixedSize()
    }
}

private struct SegItem: View {
    let p: Page
    @Binding var page: Page
    @State private var hover = false
    private var active: Bool { page == p }

    var body: some View {
        Button { page = p } label: {
            HStack(spacing: 5) {
                Image(systemName: p.icon).font(.system(size: 13, weight: .medium))
                Text(p.title).font(.system(size: 14, weight: .medium))
            }
            .padding(.horizontal, 10).padding(.vertical, 6)
            .fixedSize()
            .foregroundStyle(active || hover ? Color.appFg : Color.textTertiary)
            .background(
                RoundedRectangle(cornerRadius: 6, style: .continuous)
                    .fill(active ? Color.card : (hover ? Color.card.opacity(0.55) : .clear))
                    .shadow(color: active ? .black.opacity(0.12) : .clear, radius: 1, y: 1)
            )
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hover = $0 }
        .animation(.easeOut(duration: 0.12), value: hover)
        .clickable()
    }
}

// ============================================================================
//  统一麦克风朗读注册浮层（CAM++ 离线声纹 + 实时 ECAPA 同步写入，一录双通）
// ============================================================================
private struct MicEnrollOverlay: View {
    @EnvironmentObject var workshop: WorkshopEngine
    private var isSelf: Bool { workshop.micEnrollName == "我" }
    private var extracting: Bool { workshop.micEnrollPhase == "extracting" }

    var body: some View {
        EnrollCard(width: 470) {
            HStack(spacing: 8) {
                Image(systemName: "mic.fill").foregroundStyle(Color.brand)
                Text(isSelf ? "录入「我的声音」" : "录入「\(workshop.micEnrollName)」的声音")
                    .font(.system(size: 18, weight: .semibold))
            }
            Text(
                isSelf
                    ? "请用平时聊天的音量自然朗读下方文字（采集满 20 秒后自动完成，实时与导入录音都会记住你的声音，原始音频不留盘）："
                    : "请让「\(workshop.micEnrollName)」用自然语速说几句话，采集满 \(Int(workshop.micEnrollTarget)) 秒即可记住 TA 的声音："
            )
            .font(.system(size: 14))
            .foregroundStyle(Color.textSecondary)
            .multilineTextAlignment(.center)

            Text(kEnrollScript)
                .font(.system(size: 16)).lineSpacing(6)
                .padding(16)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(RoundedRectangle(cornerRadius: 10).fill(Color.sunken))

            VStack(spacing: 8) {
                // 实时麦克风音量电平条：开口说话立刻跳动，肉眼确认麦克风已接通
                if !extracting {
                    HStack(spacing: 8) {
                        Image(systemName: "waveform")
                            .font(.system(size: 13))
                            .foregroundStyle(workshop.micEnrollLevel > 0.15 ? Color.ok : Color.textTertiary)
                        GeometryReader { geo in
                            ZStack(alignment: .leading) {
                                Capsule().fill(Color.sunken)
                                Capsule()
                                    .fill(workshop.micEnrollLevel > 0.15 ? Color.ok : Color.textTertiary)
                                    .frame(width: max(6, geo.size.width * workshop.micEnrollLevel))
                                    .animation(.linear(duration: 0.07), value: workshop.micEnrollLevel)
                            }
                        }
                        .frame(height: 6)
                        Text(workshop.micEnrollLevel > 0.15 ? "收音中" : "请说话")
                            .font(.system(size: 12.5))
                            .foregroundStyle(workshop.micEnrollLevel > 0.15 ? Color.ok : Color.textTertiary)
                            .frame(width: 44, alignment: .trailing)
                    }
                }
                ProgressView(value: min(1.0, workshop.micEnrollProgress))
                    .tint(Color.brand)
                HStack {
                    Text(extracting
                         ? "正在保存声音特征…"
                         : String(format: "已采集有效人声 %.1f / %.0f 秒", workshop.micEnrollVoiced, workshop.micEnrollTarget))
                        .font(.system(size: 13.5)).monospacedDigit()
                        .foregroundStyle(extracting ? Color.brand : Color.textSecondary)
                    Spacer()
                    if !extracting {
                        Text("\(Int(workshop.micEnrollProgress * 100))%")
                            .font(.system(size: 13, design: .monospaced))
                            .foregroundStyle(Color.textTertiary)
                    }
                }
            }

            Button("取消") { workshop.cancelMicEnroll() }
                .controlSize(.large)
                .disabled(extracting)
                .clickable()
        }
    }
}

// 状态丸：圆角胶囊 + 彩色圆点 + 文字（聆听中/已暂停/准备中）
struct StatusPill: View {
    @EnvironmentObject var engine: Engine
    private var color: Color { engine.listening ? .ok : (engine.muted ? Color.textTertiary : .warn) }
    var body: some View {
        HStack(spacing: 6) {
            Circle().fill(color).frame(width: 9, height: 9)
            Text(engine.muted ? "已暂停" : engine.listening ? "聆听中" : "准备中")
                .font(.system(size: 13.5, weight: .medium))
        }
        .padding(.horizontal, 11).padding(.vertical, 6)
        .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(Color.card))
        .overlay(RoundedRectangle(cornerRadius: 8, style: .continuous).stroke(Color.hairline, lineWidth: 1))
        .fixedSize()
    }
}

// 注册稿子:照着读即可建好声纹(说明 + 再读提示都并入正文,读出来就是引导,稿子下方不再另设提示)。
private let kEnrollScript =
    "你好，我正在为这台设备注册我的声音。从现在起，它只会记录我本人说的话，" +
    "自动忽略身边其他人的交谈和外放的视频声音。请用平时聊天的音量，自然地把这段话读完就好，" +
    "中间停顿一下也没关系。它只采集你的声音，与你读的内容无关。读完了倒计时还没结束，从头再读一遍就行。"

// 浮层通用底座:暗化背景 + 居中卡片
private struct EnrollCard<Content: View>: View {
    let width: CGFloat
    @ViewBuilder var content: Content
    var body: some View {
        ZStack {
            Color.black.opacity(0.45).ignoresSafeArea()
            VStack(spacing: 16) { content }
                .padding(32).frame(width: width)
                .background(RoundedRectangle(cornerRadius: 16, style: .continuous).fill(Color.card))
                .overlay(RoundedRectangle(cornerRadius: 16, style: .continuous).stroke(Color.hairline, lineWidth: 1))
                .shadow(color: .black.opacity(0.3), radius: 24, y: 8)
        }
    }
}

// ============================================================================
//  注册第一段：确认须知 —— 「确定」开始朗读、「取消」关闭(两键真实生效)
// ============================================================================
private struct EnrollConfirmSheet: View {
    @EnvironmentObject var engine: Engine
    var body: some View {
        EnrollCard(width: 380) {
            Image(systemName: "checkmark.shield.fill").font(.system(size: 34)).foregroundStyle(Color.brand)
            Text("声纹注册").font(.system(size: 18, weight: .semibold))
            Text("点击确认后，照着稿子读就可以了。")
                .font(.system(size: 14)).foregroundStyle(Color.textSecondary)
                .multilineTextAlignment(.center).fixedSize(horizontal: false, vertical: true)
            HStack(spacing: 12) {
                Button("取消") { engine.dismissEnrollConfirm() }
                    .buttonStyle(.bordered).controlSize(.large).clickable()
                Button("确定") { engine.confirmEnroll() }
                    .buttonStyle(.borderedProminent).controlSize(.large).tint(Color.brand).clickable()
            }
            .padding(.top, 4)
        }
    }
}

// ============================================================================
//  注册第二段：朗读窗 —— 显示稿子 + 倒计时(读出声才倒数) + 进度 + 随时取消
//  enrolling 期间覆盖全窗;采够「有效语音」即由引擎收尾、浮层自动消失。
// ============================================================================
private struct EnrollOverlay: View {
    @EnvironmentObject var engine: Engine
    private let targetSec = 20.0     // = 引擎 ENROLL_VOICED_SEC
    private var remaining: Int { max(0, Int(ceil(targetSec - engine.enrollVoiced))) }   // 倒计时:还需朗读秒数
    var body: some View {
        EnrollCard(width: 480) {
            HStack(spacing: 8) {
                Image(systemName: "mic.fill").foregroundStyle(Color.brand)
                Text("请照着下面的文字朗读").font(.system(size: 16, weight: .semibold))
            }
            // 稿子
            Text(kEnrollScript)
                .font(.system(size: 16)).lineSpacing(6)
                .foregroundStyle(Color.appFg)
                .multilineTextAlignment(.leading).fixedSize(horizontal: false, vertical: true)
                .padding(16)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(RoundedRectangle(cornerRadius: 10).fill(Color.sunken))
            // (说明与"再读一遍"提示已并入上面的朗读稿子,此处不再重复)
            // 倒计时 + 进度
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text("\(remaining)").font(.system(size: 40, weight: .bold, design: .rounded))
                    .monospacedDigit().foregroundStyle(remaining == 0 ? Color.ok : Color.brand)
                Text("秒").font(.system(size: 15)).foregroundStyle(Color.textSecondary)
            }
            Text(remaining == 0 ? "采集完成，正在生成声纹…" : "还需朗读约这么久（读出声才会倒数）")
                .font(.caption).foregroundStyle(Color.textTertiary)
            ProgressView(value: min(1, engine.enrollProgress)).frame(width: 320)
            Button("取消") { engine.cancelEnroll() }
                .buttonStyle(.bordered).controlSize(.large).padding(.top, 4).clickable()
        }
    }
}

#Preview("首页") {
    @Previewable @StateObject var engine = Engine()
    @Previewable @StateObject var workshop = WorkshopEngine()
    HomeView(page: .constant(.home), settingsTab: .constant(.lang))
        .environmentObject(engine)
        .environmentObject(workshop)
        .frame(width: 1000, height: 700)
}

#Preview("完整导航") {
    @Previewable @StateObject var engine = Engine()
    RootView()
        .environmentObject(engine)
        .frame(width: 1000, height: 700)
}
