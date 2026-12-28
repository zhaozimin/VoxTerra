import SwiftUI
import AppKit

/*
 * [INPUT]: 依赖 Engine、WorkshopEngine、EngineLauncher、Startup、各页面 View、Color 令牌、Asset.trayIcon
 * [OUTPUT]: 对外提供 public YanRangApp(由 Sources/YanRangApp/main.swift 启动)、AppDelegate、Page、RootView、StatusPill
 * [POS]: YanRangUI 库的外壳：应用的生命周期，主窗口与它的一体顶栏，菜单栏入口。
 *        引擎、离线工坊、看管子进程的对象都由 AppDelegate 持有，窗口开不开它们都在工作
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

// @main 不在此处：代码沉到库 target(YanRangUI) 以放行预览，启动改由可执行 target 的 main.swift 调 YanRangApp.main()。
public struct YanRangApp: App {
    public init() {}
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate

    public var body: some Scene {
        // 主窗口：标题设空(根治切页时系统重画出第二个「言壤」的竞态——无文字可渲染)；
        // 原生统一工具栏 → 红绿灯与工具栏项同行；隐藏工具栏背景/分割线 + 窗口底色=页面底色 → 上下一体。
        // app 菜单名由 Info.plist 的 CFBundleName=言壤 提供，不受影响。
        Window("", id: "main") {
            RootView()
                .environmentObject(delegate.engine)
                .environmentObject(delegate.workshop)
        }
        .windowStyle(.hiddenTitleBar)   // 隐藏系统标题栏 + TopNavBar 铺至窗口最顶(ignoresSafeArea)，彻底掌控绝对居中与热区
        .defaultSize(width: 1100, height: 750)

        // 菜单栏托盘：真 logo(模板图标) + 自定义弹窗(文字可彩色)
        MenuBarExtra {
            TrayView().environmentObject(delegate.engine)
        } label: {
            Image(nsImage: Asset.trayIcon)
        }
        .menuBarExtraStyle(.window)
    }
}

// ============================================================================
//  AppDelegate —— 关窗=隐藏到托盘(不退出)；启动时拉起引擎、接着做没做完的转写；退出时两边都停
// ============================================================================
@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    let engine = Engine()
    private(set) lazy var workshop = WorkshopEngine(engine: engine)
    private let launcher = EngineLauncher()

    func applicationDidFinishLaunching(_ note: Notification) {
        let env = ProcessInfo.processInfo.environment
        let forceShow = env["YANRANG_FORCE_SHOW"] == "1" || !(env["YANRANG_INITIAL_PAGE"] ?? "").isEmpty
        if Startup.silent && !forceShow { Startup.enterBackground() }   // 静默启动:无 Dock + 关主窗,仅菜单栏后台记录
        engine.onReadyToRelaunch = { NSApplication.shared.terminate(nil) }
        launcher.start()
        workshop.resume()
    }

    // 关最后一个窗口不退出 → App 留在菜单栏(隐藏到托盘)，从 TrayView「打开主窗口」重开
    func applicationShouldTerminateAfterLastWindowClosed(_ s: NSApplication) -> Bool { false }

    func applicationWillTerminate(_ note: Notification) {
        workshop.stop()
        launcher.stop()
    }
}

// ============================================================================
//  六个页面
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
            if let issue = engine.issue, !(page == .home && issue.remedy == .models) {     // 首页自己有下载模型的引导
                IssueStrip(issue: issue, page: $page, settingsTab: $settingsTab)
            }
            content
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .background(Color.appBg)
        .ignoresSafeArea(.container, edges: .top)
        .frame(minWidth: 1020, minHeight: 680)
        .background(WindowConfigurator())
        .overlay { if let enrollment = workshop.enrollment { MicEnrollOverlay(enrollment: enrollment) } }
        .overlay { if engine.updateInfo.isForced { ForceUpdateOverlay() } }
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

/// 顶栏高度（64pt：顶栏胶囊距窗口上沿留足 14pt 呼吸空间，红绿灯 / 言壤与版本号 / 居中导航胶囊 / 运行状态丸共 y = 32pt 水平中线）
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
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 0) {
            Text("言壤").font(.system(size: 17, weight: .semibold))
            Text(".").font(.system(size: 17, weight: .semibold)).foregroundStyle(Color.brand)
            Text(appVersion).font(.system(size: 13))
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
    @EnvironmentObject var engine: Engine
    let p: Page
    @Binding var page: Page
    @State private var hover = false
    private var active: Bool { page == p }

    var body: some View {
        Button { page = p } label: {
            HStack(spacing: 5) {
                Image(systemName: p.icon).font(.system(size: 13, weight: .medium))
                Text(p.title).font(.system(size: 14, weight: .medium))
                if p == .about && engine.updateInfo.hasActionableUpdate {
                    Circle().fill(Color.brand).frame(width: 6, height: 6)
                }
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

// 状态丸：圆角胶囊 + 彩色圆点 + 文字
struct StatusPill: View {
    @EnvironmentObject var engine: Engine
    var body: some View {
        HStack(spacing: 6) {
            Circle().fill(engine.statusColor).frame(width: 9, height: 9)
            Text(engine.statusText)
                .font(.system(size: 13.5, weight: .medium))
        }
        .padding(.horizontal, 11).padding(.vertical, 6)
        .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(Color.card))
        .overlay(RoundedRectangle(cornerRadius: 8, style: .continuous).stroke(Color.hairline, lineWidth: 1))
        .fixedSize()
    }
}

// 问题条：现在记不下来、或有事要用户知道时出现在顶栏下面，每一页都看得到
private struct IssueStrip: View {
    @EnvironmentObject var engine: Engine
    let issue: Issue
    @Binding var page: Page
    @Binding var settingsTab: SettingsTab

    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(Color.warn)
            Text(issue.text).font(.system(size: 14)).fixedSize(horizontal: false, vertical: true)
                .help(issue.detail)
            Spacer(minLength: 8)
            switch issue.remedy {
            case .micSettings: button("打开系统设置") { openMicrophoneSettings() }
            case .models: button("去下载模型") { go(.models) }
            case .path: button("看看保存位置") { go(.path) }
            case .config: button("打开配置文件") { engine.openConfig() }
            case nil: EmptyView()
            }
            if issue.short == nil {         // 记不下来的问题不能关掉，解决了会自己消失
                Button("知道了") { engine.dismissIssue() }.buttonStyle(.plain)
                    .font(.system(size: 13.5)).foregroundStyle(Color.textSecondary).clickable()
            }
        }
        .padding(.horizontal, 14).padding(.vertical, 9)
        .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(Color.warn.opacity(0.12)))
        .padding(.horizontal, 20).padding(.bottom, 10)
    }

    private func button(_ title: String, action: @escaping () -> Void) -> some View {
        Button(title, action: action).controlSize(.regular).clickable()
    }

    private func go(_ tab: SettingsTab) { (settingsTab, page) = (tab, .settings) }
}

// 强更版本拦截层：架构升级或严重缺陷版本触发，暂停录音并阻断主工作区，保留本地笔记入口与一键应用内更新
private struct ForceUpdateOverlay: View {
    @EnvironmentObject var engine: Engine

    private var info: UpdateInfo { engine.updateInfo }

    var body: some View {
        ZStack {
            Color.appBg.opacity(0.94).ignoresSafeArea()
            VStack(spacing: 18) {
                Image(nsImage: Asset.logo)
                    .resizable().interpolation(.high)
                    .frame(width: 64, height: 64)
                    .shadow(color: .black.opacity(0.14), radius: 4, y: 2)

                VStack(spacing: 6) {
                    Text(info.forceTitle.isEmpty ? "需要更新言壤" : info.forceTitle)
                        .font(.system(size: 22, weight: .bold))
                    HStack(spacing: 8) {
                        Text("当前 \(appVersion)")
                        if let target = info.latest, !target.isEmpty {
                            Image(systemName: "arrow.right").font(.system(size: 11))
                            Text("v\(target)").foregroundStyle(Color.brand).fontWeight(.semibold)
                        }
                    }
                    .font(.system(size: 13, design: .monospaced))
                    .foregroundStyle(Color.textSecondary)
                }

                Text(info.forceMessage.isEmpty ? "当前版本已不再受支持，请更新后继续使用。你的本地笔记文件完好无损。" : info.forceMessage)
                    .font(.system(size: 14.5))
                    .foregroundStyle(Color.textSecondary)
                    .multilineTextAlignment(.center)
                    .fixedSize(horizontal: false, vertical: true)

                if !info.appNotes.isEmpty {
                    Text(info.appNotes)
                        .font(.system(size: 13))
                        .foregroundStyle(Color.textTertiary)
                        .multilineTextAlignment(.center)
                        .fixedSize(horizontal: false, vertical: true)
                }

                actionBlock

                Divider().padding(.vertical, 4)

                HStack(spacing: 18) {
                    if !engine.vault.isEmpty {
                        Button("打开笔记文件夹") { openFolder(engine.vault) }
                            .buttonStyle(.plain).font(.system(size: 13)).foregroundStyle(Color.info).clickable()
                    }
                    Button("前往下载页") { openLink(info.releaseURL) }
                        .buttonStyle(.plain).font(.system(size: 13)).foregroundStyle(Color.textSecondary).clickable()
                    Button("退出言壤") { NSApplication.shared.terminate(nil) }
                        .buttonStyle(.plain).font(.system(size: 13)).foregroundStyle(Color.danger).clickable()
                }
            }
            .padding(32)
            .frame(maxWidth: 460)
            .background(RoundedRectangle(cornerRadius: 16, style: .continuous).fill(Color.card))
            .overlay(RoundedRectangle(cornerRadius: 16, style: .continuous).stroke(Color.hairline, lineWidth: 1))
            .shadow(color: .black.opacity(0.18), radius: 24, y: 10)
        }
    }

    @ViewBuilder private var actionBlock: some View {
        switch info.stage {
        case .downloading:
            VStack(spacing: 8) {
                ProgressView(value: Double(info.pct), total: 100)
                    .progressViewStyle(.linear).tint(Color.brand)
                HStack {
                    Text("正在下载新版安装包 \(info.pct)%（支持断点续传）")
                        .font(.system(size: 12.5)).foregroundStyle(Color.textSecondary)
                    Spacer()
                    Button("取消") { engine.cancelUpdate() }
                        .buttonStyle(.plain).font(.system(size: 12.5)).foregroundStyle(Color.textTertiary).clickable()
                }
            }
        case .verifying:
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text("正在核验签名与 Apple 公证…").font(.system(size: 13.5)).foregroundStyle(Color.textSecondary)
            }
        case .readyToRelaunch:
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text("校验通过，正在退出并自动替换为新版…").font(.system(size: 13.5)).foregroundStyle(Color.ok)
            }
        case .restartingEngine:
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text("正在重载引擎…").font(.system(size: 13.5)).foregroundStyle(Color.textSecondary)
            }
        case .idle, .applied, .error:
            VStack(spacing: 10) {
                if !info.error.isEmpty {
                    Text(info.error)
                        .font(.system(size: 12.5)).foregroundStyle(Color.warn)
                        .multilineTextAlignment(.center)
                } else if !info.canSelfUpdate && !info.selfUpdateNote.isEmpty {
                    Text(info.selfUpdateNote)
                        .font(.system(size: 12.5)).foregroundStyle(Color.textTertiary)
                        .multilineTextAlignment(.center)
                }
                if info.canSelfUpdate, let target = info.latest, !target.isEmpty {
                    Button { engine.applyAppUpdate() } label: {
                        Label("立即更新到 v\(target)", systemImage: "arrow.down.circle.fill")
                            .font(.system(size: 14.5, weight: .semibold))
                            .foregroundStyle(.white)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 10)
                            .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(Color.brand))
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain).clickable()
                } else {
                    Button { openLink(info.releaseURL) } label: {
                        Label("打开下载页安装新版", systemImage: "arrow.up.forward.app")
                            .font(.system(size: 14.5, weight: .semibold))
                            .foregroundStyle(.white)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 10)
                            .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(Color.brand))
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain).clickable()
                }
            }
        }
    }
}

#Preview("完整导航") {
    RootView().sampled().frame(width: 1100, height: 750)
}
