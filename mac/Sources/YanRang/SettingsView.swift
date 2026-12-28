import SwiftUI
import AppKit

/*
 * [INPUT]: 依赖 Engine 的设置回显与保存、Startup(登录项/静默偏好)、ModelsTab、pickFolder、card()、Color 令牌
 * [OUTPUT]: 对外提供 SettingsView（标签页式设置：语言时区/模型下载/保存位置/关键词/参数/配置/启动）与 SettingsTab
 * [POS]: 设置页（页内胶囊标签 + 内容区）。显示的都是引擎正在用的值；关键词与参数改完点保存才发给引擎
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

// ============================================================================
//  参数定义（默认值与 settings.Params 一致，由 tests/contract/params.json 对照）
// ============================================================================
struct Param: Identifiable {
    var id: String { key }
    let name: String
    let key: String            // config.yaml 里的键，下发与回显都用它
    let min: Double, max: Double, step: Double, def: Double
    let isInt: Bool
    let lo: String, hi: String
}

let PARAMS: [Param] = [
    .init(name: "切句灵敏度", key: "vad_threshold", min: 0.30, max: 0.90, step: 0.05, def: 0.60, isInt: false, lo: "越小越易开句（噪声易误触）", hi: "越大越严（轻声可能漏）"),
    .init(name: "最短句长 (ms)", key: "min_speech_ms", min: 100, max: 1000, step: 50, def: 300, isInt: true, lo: "越小短噪声易进", hi: "越大短句被丢"),
    .init(name: "停顿断句 (ms)", key: "min_silence_ms", min: 300, max: 1500, step: 50, def: 700, isInt: true, lo: "越小切得碎", hi: "越大合成长句"),
    .init(name: "近场响度门 (dBFS)", key: "min_rms_dbfs", min: -60, max: -30, step: 1, def: -45, isInt: false, lo: "越小（更负）收得越远", hi: "越大只收很近"),
    .init(name: "声纹严格度", key: "speaker_threshold", min: 0.10, max: 0.80, step: 0.01, def: 0.35, isInt: false, lo: "越小越宽松（可能混入他人）", hi: "越大越严（可能误丢你）"),
    .init(name: "短句豁免 (s)", key: "speaker_min_verify_sec", min: 0, max: 3, step: 0.1, def: 1.2, isInt: false, lo: "越小更多短句也验", hi: "越大更多短句放行"),
    .init(name: "单句上限 (s)", key: "max_utterance_sec", min: 10, max: 60, step: 5, def: 30, isInt: true, lo: "越小切得勤", hi: "越大允许长段"),
]

// ============================================================================
//  页内标签
// ============================================================================
enum SettingsTab: CaseIterable, Identifiable {
    case lang, models, path, keywords, params, config, startup
    var id: Self { self }
    var title: String {
        switch self {
        case .lang: "语言和时区"; case .models: "模型下载"; case .path: "保存位置"; case .keywords: "关键词"
        case .params: "参数设置"; case .config: "配置文件"; case .startup: "启动"
        }
    }
    var icon: String {
        switch self {
        case .lang: "globe"; case .models: "arrow.down.circle"; case .path: "folder"; case .keywords: "tag"
        case .params: "slider.horizontal.3"; case .config: "doc.text"; case .startup: "power"
        }
    }
}

struct SettingsView: View {
    @Binding var page: Page
    @Binding var tab: SettingsTab

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Spacer(minLength: 0)
                TabsList(tab: $tab)             // 二级设置胶囊标签：水平居中，与顶栏主导航中轴线对齐
                Spacer(minLength: 0)
            }
            Group {
                switch tab {
                case .lang: LangTab()
                case .models: ModelsTab()
                case .path: PathTab()
                case .keywords: KeywordsTab()
                case .params: ParamsTab(page: $page)
                case .config: ConfigTab()
                case .startup: StartupTab()
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        }
        .padding(.horizontal, 20).padding(.bottom, 20).padding(.top, 4)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color.appBg)
    }
}

// 胶囊标签条：bg/sunken 容器 + 选中 bg/surface + 阴影（shadcn TabsList）
private struct TabsList: View {
    @Binding var tab: SettingsTab
    var body: some View {
        HStack(spacing: 2) {
            ForEach(SettingsTab.allCases) { t in TabItem(t: t, tab: $tab) }
        }
        .padding(3)
        .background(RoundedRectangle(cornerRadius: 9).fill(Color.sunken))
    }
}

private struct TabItem: View {
    let t: SettingsTab
    @Binding var tab: SettingsTab
    @State private var hover = false
    private var active: Bool { tab == t }
    var body: some View {
        Button { tab = t } label: {
            HStack(spacing: 6) {
                Image(systemName: t.icon).font(.system(size: 13.5))
                Text(t.title).font(.system(size: 14, weight: .medium))
            }
            .padding(.horizontal, 13).padding(.vertical, 6)
            .foregroundStyle(active ? Color.appFg : (hover ? Color.appFg : Color.textTertiary))
            .background(
                // 选中=实心卡片+阴影;未选中悬停=半透明卡底,明确"可点"提示(就像导航标签)
                RoundedRectangle(cornerRadius: 6)
                    .fill(active ? Color.card : (hover ? Color.card.opacity(0.55) : .clear))
                    .shadow(color: active ? .black.opacity(0.12) : .clear, radius: 1, y: 1)
            )
            .contentShape(Rectangle())
            .animation(.easeOut(duration: 0.12), value: hover)
        }
        .buttonStyle(.plain)
        .onHover { hover = $0 }
        .clickable()
    }
}

// ---------------------------------------------------------------- 语言和时区
// 直接绑定 engine 的回显字段(来自 config.yaml):选择即下命令保存、引擎写回、下拉显已存值。
// 选项值用 config 的真实取值("" = 跟随系统/无;时区用 IANA),与引擎零映射歧义。
private struct LangTab: View {
    @EnvironmentObject var engine: Engine
    private let langOpts: [(String, String)] = [("", "跟随系统"), ("zh", "简体中文"), ("en", "English"), ("ja", "日本語")]
    private let secOpts:  [(String, String)] = [("", "无"), ("zh", "简体中文"), ("en", "English"), ("ja", "日本語")]
    private let tzOpts:   [(String, String)] = [("", "跟随系统"), ("Asia/Shanghai", "Asia/Shanghai"), ("Asia/Tokyo", "Asia/Tokyo"), ("America/New_York", "America/New_York")]

    var body: some View {
        VStack(spacing: 0) {
            LangRow(label: "界面语言", hint: "窗口与菜单目前只有中文", sel: .constant("zh"), opts: [("zh", "简体中文")])
            Divider()
            LangRow(label: "主语言（转写语言）", hint: "你日常主要说的话，决定识别引擎优先识别的语言",
                    sel: Binding(get: { engine.cfgPrimaryLang }, set: { engine.setPrimaryLang($0) }), opts: langOpts)
            Divider()
            LangRow(label: "辅语言（夹杂语言）", hint: "日常夹杂的外语，用来强化识别提示",
                    sel: Binding(get: { engine.cfgSecondaryLang }, set: { engine.setSecondaryLang($0) }), opts: secOpts)
            Divider()
            LangRow(label: "时区", hint: "时间戳与当天归属日；留空跟随系统本地",
                    sel: Binding(get: { engine.cfgTimezone }, set: { engine.setTimezone($0) }), opts: tzOpts)
        }
        .padding(.horizontal, 20)
        .card()
    }
}

private struct LangRow: View {
    let label: String, hint: String
    @Binding var sel: String
    let opts: [(String, String)]
    private var current: String { opts.first { $0.0 == sel }?.1 ?? sel }      // 配置文件里手写的值，照原样显示

    var body: some View {
        HStack(spacing: 16) {
            VStack(alignment: .leading, spacing: 4) {
                Text(label).font(.system(size: 16, weight: .semibold))
                Text(hint).font(.system(size: 13.5)).foregroundStyle(Color.textTertiary)
            }
            Spacer()
            Menu {
                ForEach(opts, id: \.0) { opt in
                    Button(opt.1) { sel = opt.0 }
                }
            } label: {
                HStack(spacing: 8) {
                    Text(current).font(.system(size: 14.5)).foregroundStyle(Color.appFg)
                        .lineLimit(1).truncationMode(.tail)
                    Spacer(minLength: 8)
                    Image(systemName: "chevron.up.chevron.down")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(Color.textTertiary)
                }
                .frame(width: 184, height: 38)
                .padding(.horizontal, 13)
                .background(RoundedRectangle(cornerRadius: 7).fill(Color.card))
                .overlay(RoundedRectangle(cornerRadius: 7).stroke(Color.hairline, lineWidth: 1))
                .contentShape(Rectangle())
            }
            .menuStyle(.button)
            .buttonStyle(.plain)
            .menuIndicator(.hidden)
            .fixedSize()
            .clickable()
        }
        .padding(.vertical, 16)
    }
}

// ---------------------------------------------------------------- 保存位置
private struct PathTab: View {
    @EnvironmentObject var engine: Engine
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("语音日志保存位置").font(.system(size: 16, weight: .semibold))
            HStack(spacing: 12) {
                Text(engine.vault)
                    .font(.system(size: 14.5, design: .monospaced))
                    .lineLimit(1).truncationMode(.middle)
                    .padding(.horizontal, 12).padding(.vertical, 9)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(RoundedRectangle(cornerRadius: 7).fill(Color.sunken))
                Button("更改…") {
                    if let folder = pickFolder() { engine.setVault(folder) }
                }
                .controlSize(.large).clickable()
            }
            Text("笔记按日期写成 Markdown。保存位置所在的磁盘断开时，新记的文字先放在本机，接回后自动并入。已有的笔记不会跟着搬家。")
                .font(.system(size: 13.5)).foregroundStyle(Color.textTertiary)
        }
        .padding(22)
        .frame(maxWidth: .infinity, alignment: .leading)
        .card()
    }
}

// ---------------------------------------------------------------- 关键词
private struct KeywordsTab: View {
    @EnvironmentObject var engine: Engine
    @State private var draft: String?           // 改过还没保存的；没改过时跟着引擎走
    @State private var sent = false

    private var text: Binding<String> {
        Binding(get: { draft ?? engine.cfgKeywords }, set: { (draft, sent) = ($0, false) })
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("每行一条：直接写常用专有名称作关键词（如 言壤、Obsidian，自动作用于实时与离线转写）；需要强纠错时写「错词 = 正词」。两种写法可混用，保存即生效。")
                .font(.system(size: 13.5)).foregroundStyle(Color.textTertiary)
            KeywordsEditor(text: text)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(RoundedRectangle(cornerRadius: 7).fill(Color.sunken))
            HStack {
                if sent { SavedLabel(saving: engine.isSaving("keywords")) }
                Spacer()
                Button("保存关键词") {
                    engine.saveKeywords(text.wrappedValue)
                    (draft, sent) = (nil, true)
                }
                .controlSize(.large).keyboardShortcut(.defaultAction)
                .disabled(!engine.loaded || draft == nil).clickable()
            }
        }
        .padding(20)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .card()
    }
}

/// 点了保存之后：引擎写好之前说「正在保存」，写好了才说「已保存」。
private struct SavedLabel: View {
    let saving: Bool
    var body: some View {
        Label(saving ? "正在保存…" : "已保存，立即生效", systemImage: saving ? "ellipsis" : "checkmark")
            .font(.system(size: 13.5)).foregroundStyle(saving ? Color.textSecondary : Color.ok)
    }
}

// ============================================================================
//  关键词编辑器：自管理生命周期的 NSTextView 包装(NSViewRepresentable)。
//  根治「切走关键词页卡死」——SwiftUI 内置 TextEditor 在持有 first responder 时被
//  无 .id() 的 switch 同步销毁，AppKit 拆解带焦点的文本系统(辞 first responder /
//  注销输入法会话 / 拆 TextKit)会顶住主线程数秒。这里在 dismantleNSView 里【先让窗口
//  交出 first responder、断 delegate，再让视图被回收】，把被动同步拆解提前到可控时机。
//  与仓库既有「NSViewRepresentable 包 NSView」一脉(PulseDotRep/NavCenterer/
//  WindowConfigurator，及 voicelog/replace_ui 的原生 NSTextView)。
//  updateNSView 的 `tv.string != text` 守卫断开 textDidChange→text→updateNSView 回环。
// ============================================================================
private struct KeywordsEditor: NSViewRepresentable {
    @Binding var text: String
    func makeCoordinator() -> Coordinator { Coordinator(self) }

    func makeNSView(context: Context) -> NSScrollView {
        let tv = NSTextView()
        tv.delegate = context.coordinator
        tv.font = .monospacedSystemFont(ofSize: 14.5, weight: .regular)
        tv.isRichText = false
        tv.allowsUndo = true
        tv.drawsBackground = false                       // 等价 scrollContentBackground(.hidden)
        tv.textContainerInset = NSSize(width: 8, height: 8)
        tv.autoresizingMask = [.width]
        let sv = NSScrollView()
        sv.documentView = tv
        sv.drawsBackground = false
        sv.hasVerticalScroller = true
        return sv
    }

    func updateNSView(_ sv: NSScrollView, context: Context) {
        guard let tv = sv.documentView as? NSTextView, tv.string != text else { return }
        tv.string = text
    }

    // 病根所在：销毁前主动让窗口交出 first responder + 断 delegate，避免带焦点的 NSTextView 被同步硬拆。
    static func dismantleNSView(_ sv: NSScrollView, coordinator: Coordinator) {
        if let tv = sv.documentView as? NSTextView {
            tv.window?.makeFirstResponder(nil)
            tv.delegate = nil
        }
    }

    final class Coordinator: NSObject, NSTextViewDelegate {
        let parent: KeywordsEditor
        init(_ p: KeywordsEditor) { parent = p }
        func textDidChange(_ note: Notification) {
            guard let tv = note.object as? NSTextView else { return }
            parent.text = tv.string
        }
    }
}

// ---------------------------------------------------------------- 参数设置
private struct ParamsTab: View {
    @EnvironmentObject var engine: Engine
    @Binding var page: Page
    @State private var draft: [String: Double] = [:]        // 改过还没保存的；没改过的跟着引擎走
    @State private var sent = false

    private let cols = [GridItem(.flexible(), spacing: 12), GridItem(.flexible(), spacing: 12)]

    private func value(_ p: Param) -> Binding<Double> {
        Binding(get: { draft[p.key] ?? engine.cfgParams[p.key] ?? p.def }, set: { (draft[p.key], sent) = ($0, false) })
    }

    private func save(_ values: [String: Double]) {
        engine.saveParams(values)
        (draft, sent) = ([:], true)
    }

    var body: some View {
        VStack(spacing: 10) {
            // 4×2 紧凑宫格 + 清晰字号：一屏完整放进窗口，不出现纵向滚动条
            LazyVGrid(columns: cols, spacing: 10) {
                gateCard
                ForEach(PARAMS) { ParamCard(p: $0, value: value($0)) }
            }
            Spacer(minLength: 0)
            Divider()
            HStack(spacing: 12) {
                Spacer()
                if sent { SavedLabel(saving: engine.isSaving("params")) }
                Button { save(Dictionary(uniqueKeysWithValues: PARAMS.map { ($0.key, $0.def) })) } label: {
                    Label("恢复默认", systemImage: "arrow.counterclockwise")
                }
                .buttonStyle(.borderless).disabled(!engine.loaded).clickable()
                Button("保存设置") { save(draft) }
                    .controlSize(.large).keyboardShortcut(.defaultAction)
                    .disabled(!engine.loaded || draft.isEmpty).clickable()
            }
        }
    }

    private var gateCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text("白天实时声纹门").font(.system(size: 15.5, weight: .semibold))
                Spacer()
                Label(engine.enrolled ? "已注册" : "未注册", systemImage: "checkmark.shield.fill")
                    .font(.system(size: 13)).foregroundStyle(engine.enrolled ? Color.ok : Color.danger)
            }
            HStack {
                Toggle("过滤非本人", isOn: Binding(get: { engine.speakerOn }, set: { engine.setSpeakerGate($0) }))
                    .toggleStyle(.switch).font(.system(size: 13.5)).foregroundStyle(Color.textSecondary)
                    .disabled(!engine.enrolled).clickable()
                Spacer()
                Button { page = .contacts } label: {
                    Label("前往声纹名录", systemImage: "arrow.right.circle")
                }
                .buttonStyle(.bordered).clickable()
            }
        }
        .padding(.horizontal, 16)
        .frame(maxHeight: .infinity)            // 与同一行的滑块卡等高
        .card()
    }
}

private struct ParamCard: View {
    let p: Param
    @Binding var value: Double
    private var fmt: String {
        p.isInt ? String(Int(value.rounded())) : String(format: p.step < 0.1 ? "%.2f" : "%.1f", value)
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text(p.name).font(.system(size: 15.5, weight: .semibold))
                Spacer()
                Text(fmt).font(.system(size: 14.5, design: .monospaced))
                    .foregroundStyle(Color.textSecondary).monospacedDigit()
            }
            ParamSlider(value: $value, range: p.min...p.max, step: p.step, def: p.def)
            HStack {
                Text("← \(p.lo)")
                Spacer()
                Text("\(p.hi) →")
            }
            .font(.system(size: 12.5)).foregroundStyle(Color.textTertiary)
        }
        .padding(.horizontal, 16).padding(.vertical, 13).card()
    }
}

// 参数滑块：默认值=原点(中心刻度)，填充从原点向左/右延伸，直观展示偏移方向。
// 细轨 + 小圆钮，复刻 shadcn Slider 观感。
private struct ParamSlider: View {
    @Binding var value: Double
    let range: ClosedRange<Double>
    let step: Double
    let def: Double

    private let thumb: CGFloat = 16

    var body: some View {
        GeometryReader { geo in
            let w = geo.size.width
            let r = thumb / 2
            let usable = max(1, w - thumb)
            let lo = range.lowerBound
            let span = range.upperBound - lo
            let curX = r + CGFloat(min(1, max(0, (value - lo) / span))) * usable      // 配置文件里可以手写超出滑块范围的值
            let defX = r + CGFloat((def - lo) / span) * usable

            ZStack(alignment: .leading) {
                Capsule().fill(Color.sunken).frame(height: 5)                 // 轨道
                Capsule().fill(Color.brand)                                   // 偏移填充(原点→当前)
                    .frame(width: abs(curX - defX), height: 5)
                    .offset(x: min(curX, defX))
                Capsule().fill(Color.hairlineStrong).frame(width: 2, height: 11)   // 原点刻度=默认值
                    .offset(x: defX - 1)
                Circle().fill(.white).frame(width: thumb, height: thumb)      // 圆钮
                    .overlay(Circle().stroke(Color.hairlineStrong, lineWidth: 1))
                    .shadow(color: .black.opacity(0.18), radius: 1.5, y: 1)
                    .offset(x: curX - r)
            }
            .frame(height: thumb)
            .contentShape(Rectangle())
            .gesture(DragGesture(minimumDistance: 0).onChanged { g in
                let frac = max(0, min(1, (g.location.x - r) / usable))
                let raw = lo + Double(frac) * span
                let snapped = (raw / step).rounded() * step
                value = min(range.upperBound, max(lo, snapped))
            })
        }
        .frame(minWidth: 120, minHeight: thumb, maxHeight: thumb)   // 防极窄容器下圆钮/刻度溢出轨道
    }
}

// ---------------------------------------------------------------- 配置文件
private struct ConfigTab: View {
    @EnvironmentObject var engine: Engine
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("高级配置文件（config.yaml）").font(.system(size: 16, weight: .semibold))
            Text("这里是全部设置的底层文件，含术语偏置、回退目录等界面之外的项。改完保存，几秒内生效；一般用户无需打开。")
                .font(.system(size: 13.5)).foregroundStyle(Color.textTertiary)
            Button("在文本编辑器中打开") { engine.openConfig() }.controlSize(.large).clickable()
        }
        .padding(22)
        .frame(maxWidth: .infinity, alignment: .leading)
        .card()
    }
}

// ---------------------------------------------------------------- 启动
private struct StartupTab: View {
    @AppStorage(Startup.kSilent) private var silent = false
    @State private var atLogin = false

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            SwitchRow(title: "开机自启", hint: "登录系统后自动启动言壤",
                      isOn: Binding(get: { atLogin }, set: { on in
                          Startup.launchAtLogin = on
                          atLogin = Startup.launchAtLogin
                      }))
            Divider()
            SwitchRow(title: "静默启动", hint: "启动时不显示窗口，直接在后台记录；需要时从菜单栏「打开主窗口」",
                      isOn: $silent)
        }
        .padding(.horizontal, 20)
        .card()
        .onAppear { atLogin = Startup.launchAtLogin }
    }
}

private struct SwitchRow: View {
    let title: String
    let hint: String
    @Binding var isOn: Bool
    var body: some View {
        HStack(spacing: 16) {
            VStack(alignment: .leading, spacing: 4) {
                Text(title).font(.system(size: 16, weight: .semibold))
                Text(hint).font(.system(size: 13.5)).foregroundStyle(Color.textTertiary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer()
            Toggle("", isOn: $isOn).toggleStyle(.switch).labelsHidden().clickable()
        }
        .padding(.vertical, 16)
    }
}

#Preview {
    SettingsView(page: .constant(.settings), tab: .constant(.params)).sampled().frame(width: 1000, height: 700)
}
