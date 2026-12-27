import SwiftUI
import AppKit

/*
 * [INPUT]: 依赖 Engine、Startup(登录项/静默偏好)、card()、Color 令牌
 * [OUTPUT]: 对外提供 SettingsView（标签页式设置：语言时区/模型下载/保存位置/关键词/参数/配置/启动）
 * [POS]: 设置页，1:1 复刻 desktop/src/pages/Settings.tsx（页内胶囊标签 + 内容区）；模型下载页驱动 Engine.models
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

// ============================================================================
//  参数定义（与 Python 引擎 settings_ui.PARAMS 一致）
// ============================================================================
struct Param: Identifiable {
    var id: String { name }
    let name: String
    let key: String            // 对应 config.yaml 键(下发 set_params / 从回显取值)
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
            LangRow(label: "界面语言", hint: "菜单与窗口显示的语言",
                    sel: Binding(get: { engine.cfgUILang }, set: { engine.setUILang($0) }), opts: langOpts)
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
    private var current: String { opts.first { $0.0 == sel }?.1 ?? "" }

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

// ---------------------------------------------------------------- 模型下载
private struct ModelsTab: View {
    @EnvironmentObject var engine: Engine
    @EnvironmentObject var workshop: WorkshopEngine
    @State private var showMoreModels = false

    private var turboModel: ModelItem? { engine.models.first(where: { $0.id == "turbo" }) }
    private var senseVoiceModel: ModelItem? { engine.models.first(where: { $0.id == "sensevoice" }) }
    private var extraModels: [ModelItem] {
        engine.models.filter { $0.id != "turbo" && $0.id != "sensevoice" }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            VStack(alignment: .leading, spacing: 4) {
                Text("本地语音模型").font(.system(size: 16, weight: .semibold))
                Text("模型下载后全程在你自己的电脑上离线运行，选一张下载完成即可直接使用。")
                    .font(.system(size: 13.5)).foregroundStyle(Color.textTertiary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 18).padding(.vertical, 13).card()

            if let note = engine.modelNote {
                HStack(spacing: 8) {
                    Image(systemName: "arrow.clockwise.circle")
                    Text(note).fixedSize(horizontal: false, vertical: true)
                }
                .font(.system(size: 13)).foregroundStyle(Color.textSecondary)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 14).padding(.vertical, 9)
                .background(Color.brandSubtle, in: RoundedRectangle(cornerRadius: 8))
            }

            // 双主卡并排：标准推荐(Whisper Turbo) + 轻量快速(SenseVoice)
            HStack(spacing: 12) {
                if let m = turboModel {
                    FeaturedModelCard(
                        model: m,
                        badgeText: "标准推荐",
                        badgeFg: Color.brand,
                        badgeBg: Color.brandSubtle
                    )
                }
                if let m = senseVoiceModel {
                    FeaturedModelCard(
                        model: m,
                        badgeText: "轻量快速",
                        badgeFg: Color.info,
                        badgeBg: Color.info.opacity(0.14)
                    )
                }
            }
            .fixedSize(horizontal: false, vertical: true)

            // 离线多人分声组件（大白话，无技术术语）
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 6) {
                        Text("离线多人分声组件")
                            .font(.system(size: 15.5, weight: .semibold))
                        if workshop.modelsReady {
                            Badge(text: "已就绪", fg: Color.ok, bg: Color.ok.opacity(0.15))
                        }
                    }
                    Text("导入录音文件时自动区分不同说话人；首次导入录音也会自动下载。")
                        .font(.system(size: 13)).foregroundStyle(Color.textTertiary)
                }
                Spacer()
                Text("≈ 30 MB").font(.system(size: 13, design: .monospaced))
                    .foregroundStyle(Color.textTertiary).frame(width: 78, alignment: .trailing)
                Group {
                    if workshop.modelsReady {
                        Label("已就绪", systemImage: "checkmark.circle.fill")
                            .font(.system(size: 13.5)).foregroundStyle(Color.ok)
                    } else {
                        Button { workshop.downloadDiarizeModels() } label: {
                            Label("下载", systemImage: "arrow.down.circle")
                        }
                        .buttonStyle(.bordered).tint(Color.brand).clickable()
                    }
                }
                .frame(width: 156, alignment: .trailing)
            }
            .padding(.horizontal, 18).padding(.vertical, 13)
            .card()

            // 其余模型档位折叠收纳（默认收起，减少小白选择负担）
            VStack(alignment: .leading, spacing: 0) {
                Button {
                    withAnimation(.easeInOut(duration: 0.16)) { showMoreModels.toggle() }
                } label: {
                    HStack(spacing: 8) {
                        Image(systemName: showMoreModels ? "chevron.down" : "chevron.right")
                            .font(.system(size: 12, weight: .semibold))
                            .foregroundStyle(Color.textTertiary)
                            .frame(width: 14)
                        Text("更多模型档位（可选）")
                            .font(.system(size: 14.5, weight: .medium))
                            .foregroundStyle(Color.textSecondary)
                        Text("Whisper Small / Base / Tiny")
                            .font(.system(size: 12.5))
                            .foregroundStyle(Color.textTertiary)
                        Spacer()
                    }
                    .padding(.horizontal, 18).padding(.vertical, 12)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .clickable()

                if showMoreModels {
                    Divider()
                    VStack(spacing: 0) {
                        ForEach(Array(extraModels.enumerated()), id: \.element.id) { i, m in
                            if i > 0 { Divider() }
                            ModelRow(model: m)
                        }
                    }
                    .padding(.horizontal, 18)
                }
            }
            .card()
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .onAppear {
            workshop.checkModelsReady()
            engine.refreshLocalModels()
        }
    }
}

/// 主推双卡：标准推荐(Whisper Turbo) / 轻量快速(SenseVoice)
private struct FeaturedModelCard: View {
    @EnvironmentObject var engine: Engine
    @EnvironmentObject var workshop: WorkshopEngine
    let model: ModelItem
    let badgeText: String
    let badgeFg: Color
    let badgeBg: Color

    private var isSenseVoice: Bool { model.id == "sensevoice" }
    private var isActive: Bool {
        if isSenseVoice {
            return workshop.activeAsrModelID == "sensevoice" && workshop.sensevoiceReady
        }
        return workshop.activeAsrModelID == model.id && model.state == .downloaded
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 6) {
                Text(model.name).font(.system(size: 17, weight: .bold))
                Badge(text: badgeText, fg: badgeFg, bg: badgeBg)
                if isActive { Badge(text: "使用中", fg: Color.ok, bg: Color.ok.opacity(0.15)) }
                Spacer()
                Text(model.sizeText)
                    .font(.system(size: 13, design: .monospaced))
                    .foregroundStyle(Color.textTertiary)
            }
            Text(model.desc)
                .font(.system(size: 13.5))
                .foregroundStyle(Color.textSecondary)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 4)
            HStack {
                Spacer()
                ModelActionControl(model: model)
            }
        }
        .padding(18)
        .frame(maxWidth: .infinity, alignment: .leading)
        .card()
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .stroke(isActive ? Color.ok.opacity(0.55) : .clear, lineWidth: 1.5)
        )
    }
}

private struct ModelRow: View {
    @EnvironmentObject var engine: Engine
    @EnvironmentObject var workshop: WorkshopEngine
    let model: ModelItem

    private var isActive: Bool {
        workshop.activeAsrModelID == model.id && model.state == .downloaded
    }

    var body: some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 6) {
                    Text(model.name).font(.system(size: 15, weight: .semibold))
                    if isActive { Badge(text: "使用中", fg: Color.ok, bg: Color.ok.opacity(0.15)) }
                }
                Text(model.desc).font(.system(size: 13)).foregroundStyle(Color.textTertiary)
            }
            Spacer()
            Text(model.sizeText).font(.system(size: 13, design: .monospaced))
                .foregroundStyle(Color.textTertiary).monospacedDigit()
                .frame(width: 78, alignment: .trailing)
            ModelActionControl(model: model).frame(width: 156, alignment: .trailing)
        }
        .padding(.vertical, 9)
    }
}

private struct ModelActionControl: View {
    @EnvironmentObject var engine: Engine
    @EnvironmentObject var workshop: WorkshopEngine
    let model: ModelItem

    private var isSenseVoice: Bool { model.id == "sensevoice" }
    private var isActive: Bool {
        if isSenseVoice {
            return workshop.activeAsrModelID == "sensevoice" && workshop.sensevoiceReady
        }
        return workshop.activeAsrModelID == model.id && model.state == .downloaded
    }

    var body: some View {
        if isSenseVoice {
            if workshop.sensevoiceDownloading {
                HStack(spacing: 8) {
                    ProgressView(value: workshop.sensevoicePct).frame(width: 78)
                    Text("\(Int(workshop.sensevoicePct * 100))%")
                        .font(.system(size: 13, design: .monospaced))
                        .monospacedDigit().foregroundStyle(Color.textSecondary)
                }
            } else if workshop.sensevoiceReady {
                if isActive {
                    Label("已就绪", systemImage: "checkmark.circle.fill")
                        .font(.system(size: 13.5)).foregroundStyle(Color.ok)
                } else {
                    HStack(spacing: 8) {
                        Button { workshop.selectAsrModel("sensevoice", engine: engine) } label: {
                            Label("使用", systemImage: "checkmark.circle")
                        }
                        .buttonStyle(.bordered).tint(Color.brand).clickable()
                        Button(role: .destructive) { workshop.deleteSenseVoice(engine: engine) } label: {
                            Image(systemName: "trash")
                        }
                        .buttonStyle(.bordered).clickable()
                        .help("删除此模型")
                    }
                }
            } else {
                Button {
                    workshop.downloadSenseVoice { engine.refreshLocalModels() }
                } label: {
                    Label("下载", systemImage: "arrow.down.circle")
                }
                .buttonStyle(.borderedProminent).tint(Color.brand).clickable()
            }
        } else {
            switch model.state {
            case .notDownloaded:
                Button { engine.downloadModel(model.id) } label: {
                    Label("下载", systemImage: "arrow.down.circle")
                }
                .buttonStyle(.borderedProminent).tint(Color.brand).clickable()
            case .downloading(let p):
                HStack(spacing: 8) {
                    ProgressView(value: p).frame(width: 66)
                    Text("\(Int(p * 100))%").font(.system(size: 13, design: .monospaced))
                        .monospacedDigit().foregroundStyle(Color.textSecondary)
                    Button { engine.cancelModel(model.id) } label: {
                        Image(systemName: "xmark.circle.fill")
                    }
                    .buttonStyle(.plain).foregroundStyle(Color.textTertiary).clickable()
                    .help("停止下载（已下部分保留，下次续传）")
                }
            case .downloaded:
                if isActive {
                    Label("已就绪", systemImage: "checkmark.circle.fill")
                        .font(.system(size: 13.5)).foregroundStyle(Color.ok)
                } else {
                    HStack(spacing: 8) {
                        Button { workshop.selectAsrModel(model.id, engine: engine) } label: {
                            Label("使用", systemImage: "checkmark.circle")
                        }
                        .buttonStyle(.bordered).tint(Color.brand).clickable()
                        Button(role: .destructive) { engine.deleteModel(model.id) } label: {
                            Image(systemName: "trash")
                        }
                        .buttonStyle(.bordered).clickable()
                        .help("删除此模型")
                    }
                }
            }
        }
    }
}

// 小徽标（推荐/使用中）
private struct Badge: View {
    let text: String, fg: Color, bg: Color
    var body: some View {
        Text(text).font(.system(size: 11.5, weight: .semibold))
            .padding(.horizontal, 7).padding(.vertical, 2)
            .background(Capsule().fill(bg)).foregroundStyle(fg)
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
                    let panel = NSOpenPanel()
                    panel.canChooseDirectories = true
                    panel.canChooseFiles = false
                    panel.allowsMultipleSelection = false
                    panel.prompt = "选择"
                    if panel.runModal() == .OK, let url = panel.url {
                        engine.setVault(url.path)
                    }
                }
                .controlSize(.large).clickable()
            }
            Text("笔记按日期写成 Markdown；外置盘掉线会自动回退内置备用盘，绝不丢字。")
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
    @State private var text = ""
    @State private var saved = false
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("每行一条：直接写常用专有名称作关键词（如 言壤、Obsidian，自动作用于实时与离线转写）；需要强纠错时写「错词 = 正词」。两种写法可混用，保存即生效。")
                .font(.system(size: 13.5)).foregroundStyle(Color.textTertiary)
            KeywordsEditor(text: $text)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(RoundedRectangle(cornerRadius: 7).fill(Color.sunken))
            HStack {
                if saved { Label("已保存，即时生效", systemImage: "checkmark").font(.system(size: 13.5)).foregroundStyle(Color.ok) }
                Spacer()
                Button("保存关键词") { engine.saveKeywords(text); saved = true }
                    .controlSize(.large).keyboardShortcut(.defaultAction).clickable()
            }
        }
        .padding(20)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .card()
        .onAppear { text = engine.cfgKeywords }
        .onChange(of: text) { _, _ in saved = false }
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
    @EnvironmentObject var workshop: WorkshopEngine
    @Binding var page: Page
    @State private var vals: [String: Double] = Dictionary(uniqueKeysWithValues: PARAMS.map { ($0.name, $0.def) })
    @State private var saved = false

    private let cols = [GridItem(.flexible(), spacing: 12), GridItem(.flexible(), spacing: 12)]
    private var voiceEnrolled: Bool {
        engine.enrolled || workshop.contacts.contains(where: { $0.role == "self" && $0.sample_count > 0 })
    }

    var body: some View {
        VStack(spacing: 10) {
            // 4×2 紧凑宫格 + 清晰字号：一屏完整放进窗口，不出现纵向滚动条
            LazyVGrid(columns: cols, spacing: 10) {
                VStack(alignment: .leading, spacing: 10) {
                    HStack {
                        Text("白天实时声纹门").font(.system(size: 15.5, weight: .semibold))
                        Spacer()
                        HStack(spacing: 4) {
                            Image(systemName: "checkmark.shield.fill").font(.system(size: 13))
                            Text(voiceEnrolled ? "已注册" : "未注册").font(.system(size: 13))
                        }
                        .foregroundStyle(voiceEnrolled ? Color.ok : Color.danger)
                    }
                    HStack {
                        HStack(spacing: 8) {
                            Text("过滤非本人").font(.system(size: 13.5)).foregroundStyle(Color.textSecondary)
                            Toggle("", isOn: Binding(
                                get: { engine.speakerOn },
                                set: { engine.setSpeakerGate($0) }
                            )).toggleStyle(.switch).labelsHidden()
                                .disabled(!voiceEnrolled).clickable()
                        }
                        Spacer()
                        Button { page = .contacts } label: {
                            Label("前往声纹名录", systemImage: "arrow.right.circle")
                        }
                        .buttonStyle(.bordered).clickable()
                    }
                }
                .padding(.horizontal, 16).padding(.vertical, 14).card()

                ForEach(PARAMS) { p in
                    ParamCard(p: p, value: Binding(
                        get: { vals[p.name] ?? p.def },
                        set: { vals[p.name] = $0; saved = false }
                    ))
                }
            }
            Spacer(minLength: 0)
            Divider()
            HStack(spacing: 12) {
                Spacer()
                if saved {
                    Label("已保存，即时生效", systemImage: "checkmark")
                        .font(.system(size: 13.5)).foregroundStyle(Color.ok)
                }
                Button {
                    for p in PARAMS { vals[p.name] = p.def }
                    engine.saveParams(paramPayload()); saved = true
                } label: {
                    Label("恢复默认", systemImage: "arrow.counterclockwise")
                }
                .buttonStyle(.borderless).clickable()
                Button("保存设置") { engine.saveParams(paramPayload()); saved = true }
                    .controlSize(.large).keyboardShortcut(.defaultAction).clickable()
            }
        }
        .onAppear { for p in PARAMS { if let v = engine.cfgParams[p.key] { vals[p.name] = v } } }
    }

    private func paramPayload() -> [String: Double] {
        Dictionary(uniqueKeysWithValues: PARAMS.map { ($0.key, vals[$0.name] ?? $0.def) })
    }
}

private struct ParamCard: View {
    let p: Param
    @Binding var value: Double
    private var fmt: String {
        p.isInt ? String(Int(value.rounded())) : String(format: p.step < 0.05 ? "%.2f" : "%.1f", value)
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
            let curX = r + CGFloat((value - lo) / span) * usable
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
            Text("这里是全部设置的底层文件，含术语偏置、回退目录等界面之外的项。改完重启生效，一般用户无需打开。")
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
    @Previewable @StateObject var engine = Engine()
    @Previewable @StateObject var workshop = WorkshopEngine()
    SettingsView(page: .constant(.settings), tab: .constant(.models))
        .environmentObject(engine)
        .environmentObject(workshop)
        .frame(width: 1000, height: 700)
}
