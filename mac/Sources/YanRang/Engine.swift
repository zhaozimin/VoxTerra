import Foundation
import SwiftUI

/*
 * [INPUT]: 依赖 Bridge 的状态与命令通道、NoteFolder 的笔记读取、Theme 的状态配色
 * [OUTPUT]: 对外提供 @MainActor Engine(ObservableObject)、Phase、Issue、UpdateState、UpdateStage、UpdateInfo、ModelItem/ModelState、appVersion
 * [POS]: 界面眼中的实时引擎，各页面经 @EnvironmentObject 使用：每秒读一次状态，把用户的动作变成命令。
 *        「现在到底在不在听」只在这里判定一次，状态丸、托盘、首页说法一致
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

/// 版本号由打包脚本从 voicelog/engine.py 写进 Info.plist；直接从源码运行时没有。
let appVersion = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String).map { "v" + $0 } ?? "开发版"

/// 引擎此刻在做什么。
enum Phase { case starting, listening, paused, down }

enum UpdateState: Equatable {
    case unchecked, checking, upToDate, failed, available(String), hotPatch(String), forced(String?)
}

enum UpdateStage: String, Equatable {
    case idle
    case downloading
    case verifying
    case restartingEngine = "restarting_engine"
    case readyToRelaunch = "ready_to_relaunch"
    case applied
    case error
}

struct UpdateInfo: Equatable {
    var mode = "none"
    var latest: String? = nil
    var patchID = ""
    var patchAvailable = ""
    var patchNotes = ""
    var appNotes = ""
    var forceTitle = ""
    var forceMessage = ""
    var stage = UpdateStage.idle
    var pct = 0
    var error = ""
    var canSelfUpdate = false
    var selfUpdateNote = ""
    var releaseURL = "https://github.com/zhaozimin/VoxTerra/releases/latest"

    var isForced: Bool { mode == "force" }
    var hasActionableUpdate: Bool { mode == "force" || mode == "optional" || mode == "hot_patch" }
    var isBusy: Bool {
        stage == .downloading || stage == .verifying || stage == .restartingEngine || stage == .readyToRelaunch
    }
}

// ============================================================================
//  语音模型
// ============================================================================
enum ModelState: Equatable {
    case notDownloaded
    case downloading(Double)   // 0...1
    case downloaded
}

struct ModelItem: Identifiable, Equatable {
    let id: String             // 与 model_fetch.MODEL_IDS 相同
    let name: String
    let tag: String            // 主推的两档才有
    let sizeText: String
    let desc: String
    var state = ModelState.notDownloaded

    var label: String { tag.isEmpty ? name : "\(tag)（\(name)）" }

    static let all: [ModelItem] = [
        .init(id: "turbo", name: "Whisper Turbo", tag: "标准推荐", sizeText: "≈ 1.5 GB", desc: "中英混说最准、自带标点，日常记录与专业内容首选"),
        .init(id: "sensevoice", name: "SenseVoice", tag: "轻量快速", sizeText: "≈ 160 MB", desc: "体积小下载快、纯中文极速，节省空间首选"),
        .init(id: "small", name: "Whisper Small", tag: "", sizeText: "≈ 480 MB", desc: "速度与准确度均衡"),
        .init(id: "base", name: "Whisper Base", tag: "", sizeText: "≈ 145 MB", desc: "速度快，日常口语足够"),
        .init(id: "tiny", name: "Whisper Tiny", tag: "", sizeText: "≈ 75 MB", desc: "最快最省，准确度一般，随手速记够用"),
    ]
}

// ============================================================================
//  问题提示
// ============================================================================
/// 此刻最该让用户知道的一个问题。代号与 engine.py 的 issue() 一一对应，另有 engine_down 由界面自己判定。
struct Issue: Equatable {
    enum Remedy { case micSettings, models, path, config }

    let text: String                // 发生了什么、会怎样
    let short: String?              // 有它就说明现在记不下来，状态丸改为显示它
    let remedy: Remedy?
    let detail: String              // 原始原因，悬停可见

    static let engineDown = Issue("录音引擎没有运行，正在重新启动，现在说的话记不下来。", short: "没有运行")

    private init(_ text: String, short: String? = nil, _ remedy: Remedy? = nil, detail: String = "") {
        (self.text, self.short, self.remedy, self.detail) = (text, short, remedy, detail)
    }

    init?(code: String, detail: String) {
        switch code {
        case "mic_denied": self.init("没有麦克风权限，现在什么都记不下来。请在系统设置里允许言壤使用麦克风。", short: "没有麦克风权限", .micSettings)
        case "mic_lost": self.init("麦克风打不开，正在反复重试。", short: "麦克风断开", detail: detail)
        case "model_missing": self.init("还没有语音模型，听到的话没法变成文字。", short: "缺语音模型", .models)
        case "asr_failed": self.init("刚才有一句话没能识别出来，正在继续听。", detail: detail)
        case "not_saved": self.init("笔记写不进去，新记的文字先留在内存里，能写时自动补上。请检查保存位置。", short: "笔记写不进去", .path, detail: detail)
        case "on_fallback": self.init("保存位置所在的磁盘没有连接，新记的文字先放在本机，接回磁盘后自动并入。", .path, detail: detail)
        case "mic_silent": self.init("麦克风很久没有任何声音，请检查它是不是被静音了。", short: "听不到声音")
        case "gate_down": self.init("声纹识别没有加载成功，暂时会把所有人的话都记下来。", detail: detail)
        case "vault_rejected": self.init("不能存到「\(detail)」，仍然用原来的位置。", .path)
        case "config_problem": self.init(detail, .config)
        case "mic_substitute": self.init("指定的麦克风「\(detail)」没有连接，正在用系统默认的。", .config)
        default: return nil
        }
    }
}

// ============================================================================
//  Engine
// ============================================================================
@MainActor
final class Engine: ObservableObject {
    // —— 此刻 ——
    @Published private(set) var phase = Phase.starting
    @Published private(set) var issue: Issue?
    @Published private(set) var muted = false
    @Published private(set) var lagSec = 0                  // 还没识别完的声音有多长，取整十秒；不到 20 秒不提
    @Published private(set) var count = 0
    @Published private(set) var dropped = 0
    // —— 模型与声纹 ——
    @Published private(set) var models = ModelItem.all
    @Published private(set) var modelID = ""                // 正在用哪一档；配置里写了别的模型时为空
    @Published private(set) var modelName = ""              // 那个模型的目录名
    @Published private(set) var modelReady = false
    @Published private(set) var modelNote: String?          // 上次下载没有完成的说明
    @Published private(set) var diarizeReady = false        // 离线分声组件是否已下载
    @Published private(set) var enrolled = false
    @Published private(set) var speakerOn = false
    // —— 笔记 ——
    @Published private(set) var vault = ""
    @Published private(set) var todayKey = Day.today()      // 引擎时区的今天
    @Published private(set) var today: [LogLine] = []
    @Published private(set) var days: Set<String> = []      // 有笔记的日子
    @Published private(set) var notesVersion = 0            // 笔记有变化就加一，历史页据此重读
    // —— 设置回显 ——
    @Published private(set) var loaded = false              // 读到过引擎的设置；此前界面上的都是默认值，不能拿去保存
    @Published private(set) var cfgPrimaryLang = ""
    @Published private(set) var cfgSecondaryLang = ""
    @Published private(set) var cfgTimezone = ""
    @Published private(set) var cfgKeywords = ""
    @Published private(set) var cfgParams: [String: Double] = [:]
    @Published private(set) var update = UpdateState.unchecked
    @Published private(set) var updateInfo = UpdateInfo()

    /// 整包校验通过、准备退出由外部 helper 替换并重启时触发，由 AppDelegate 接 NSApplication.shared.terminate。
    var onReadyToRelaunch: (() -> Void)?

    /// 用户刚改、引擎还没执行到的内容：字段 → 那条命令的编号。执行到之前守住界面上的新值，不被旧状态闪回。
    @Published private var awaiting: [String: String] = [:]

    private let bridge: Bridge
    private var latest: EngineState?
    private var quietBeats = 0              // 连续几拍没见到新状态
    private var everAlive = false
    private var relaunchTriggered = false
    private var dismissed: Issue?
    private var notesSeen: NotesStamp?
    private var readingNotes = false
    private var timer: Timer?

    init(root: URL = dataFolder, ticking: Bool = true) {
        bridge = Bridge(root: root)
        reload()
        guard ticking else { return }
        let timer = Timer(timeInterval: 1, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.reload() }
        }
        RunLoop.main.add(timer, forMode: .common)       // 打开菜单、拖动滚动条时也照常刷新
        self.timer = timer
    }

    deinit { timer?.invalidate() }

    // ========================================================================
    //  状态 → 界面
    // ========================================================================
    func reload() {
        latest = bridge.read() ?? latest
        let alive = latest.map { Date().timeIntervalSince1970 - $0.heartbeat < 6 } ?? false
        quietBeats = alive ? 0 : quietBeats + 1
        everAlive = everAlive || alive
        guard let s = latest else { return showPhase() }

        let left = awaiting.filter { $0.value > s.done }
        if left.count != awaiting.count { awaiting = left }

        follow("muted", \.muted, s.muted)
        set(\.lagSec, s.backlog_sec < 20 ? 0 : Int(s.backlog_sec / 10) * 10)
        showPhase()
        showModels(s.model)
        set(\.enrolled, s.speaker.enrolled)
        follow("speaker_gate", \.speakerOn, s.speaker.gate_on)

        set(\.loaded, true)
        follow("primary_language", \.cfgPrimaryLang, s.settings.primary_language)
        follow("secondary_language", \.cfgSecondaryLang, s.settings.secondary_language)
        follow("timezone", \.cfgTimezone, s.settings.timezone)
        follow("keywords", \.cfgKeywords, s.settings.keywords)
        follow("params", \.cfgParams, s.settings.params)
        follow("update", \.update, UpdateState(s.update))
        follow("update", \.updateInfo, UpdateInfo(s.update))
        if alive, s.update.stage == "ready_to_relaunch", !relaunchTriggered, let handler = onReadyToRelaunch {
            relaunchTriggered = true
            handler()
        }

        set(\.vault, s.vault)
        // 引擎没在运行时，状态可能是昨天留下的，今天是哪天要自己算
        let day = alive ? s.today_key : Day.today(in: s.settings.timezone)
        set(\.todayKey, day)
        set(\.count, s.today_key == day ? s.count : 0)
        set(\.dropped, s.today_key == day ? s.dropped : 0)
        refreshNotes(today: alive ? s.today_file : "\(s.vault)/\(day).md", count: s.count)
    }

    /// 只在新值不同时才写：每次写都会让用到它的页面重算，静止时不该有任何重绘。
    private func set<T: Equatable>(_ path: ReferenceWritableKeyPath<Engine, T>, _ value: T) {
        if self[keyPath: path] != value { self[keyPath: path] = value }
    }

    private func follow<T: Equatable>(_ field: String, _ path: ReferenceWritableKeyPath<Engine, T>, _ reported: T) {
        if awaiting[field] == nil { set(path, reported) }
    }

    private func showPhase() {
        let phase: Phase
        if quietBeats >= (everAlive ? 5 : 60) {     // 电脑刚睡醒时状态都是旧的，等几拍；头一分钟引擎可能还在加载
            phase = .down
        } else if let s = latest, everAlive {
            phase = muted ? .paused : s.live ? .listening : .starting
        } else {
            phase = .starting
        }
        set(\.phase, phase)

        let now = phase == .down ? .engineDown
            : everAlive ? latest.flatMap { Issue(code: $0.issue.code, detail: $0.issue.detail) } : nil
        if now != dismissed { dismissed = nil }
        set(\.issue, now == dismissed ? nil : now)
    }

    private func showModels(_ m: EngineState.Model) {
        follow("model", \.modelID, m.id)
        follow("model", \.modelName, m.name)
        follow("model", \.modelReady, m.ready)
        follow("model", \.models, ModelItem.all.map { item in
            var item = item
            item.state = m.dl_id == item.id ? .downloading(Double(m.pct) / 100)
                : m.downloaded.contains(item.id) ? .downloaded : .notDownloaded
            return item
        })
        let name = ModelItem.all.first { $0.id == m.result_id }?.name ?? ""
        switch m.result {
        case "fail": follow("model", \.modelNote, "「\(name)」没有下载完，进度已保留。再点「下载」会接着下。")
        case "cancelled": follow("model", \.modelNote, "「\(name)」已停止下载，进度已保留。再点「下载」会接着下。")
        default: follow("model", \.modelNote, nil)
        }
        set(\.diarizeReady, m.diarize_ready)
    }

    // ---------------- 状态丸、托盘、首页共用的说法 ----------------
    /// 现在说的话为什么记不下来；记得下来、或是自己暂停的，为空。
    private var obstacle: String? {
        if updateInfo.isForced { return "需要更新" }
        if phase == .paused { return nil }
        return issue?.short ?? (phase == .listening && !modelReady ? "正在下载模型" : nil)
    }

    /// 真的在听，并且记得下来。
    var working: Bool { phase == .listening && obstacle == nil }

    var statusText: String {
        if let obstacle { return obstacle }
        switch phase {
        case .starting: return "准备中"
        case .listening: return "聆听中"
        case .paused: return "已暂停"
        case .down: return "没有运行"
        }
    }

    var statusColor: Color { working ? .ok : phase == .paused ? .textTertiary : .warn }

    var modelLabel: String { models.first { $0.id == modelID }?.label ?? modelName }

    func dismissIssue() {
        dismissed = issue
        issue = nil
    }

    // ========================================================================
    //  笔记
    // ========================================================================
    private struct NotesStamp: Equatable, Sendable {
        let count: Int, file: String, folder: String, fileChanged: Date?, folderChanged: Date?
    }

    /// 笔记变了才重读。说了新的话、离线转写并进来、用户自己改了文件、换了保存位置，都会改动这几个修改时刻。
    private func refreshNotes(today file: String, count: Int) {
        guard !readingNotes else { return }
        readingNotes = true
        Task {
            if let (today, days, stamp) = await Self.readNotes(count, file, vault, seen: notesSeen) {
                notesSeen = stamp
                set(\.today, today)
                set(\.days, days)
                notesVersion += 1
            }
            readingNotes = false
        }
    }

    private nonisolated static func readNotes(
        _ count: Int, _ file: String, _ folder: String, seen: NotesStamp?
    ) async -> ([LogLine], Set<String>, NotesStamp)? {
        func changed(_ path: String) -> Date? {
            (try? FileManager.default.attributesOfItem(atPath: path))?[.modificationDate] as? Date
        }
        let stamp = NotesStamp(count: count, file: file, folder: folder, fileChanged: changed(file), folderChanged: changed(folder))
        if stamp == seen { return nil }
        return (NoteFolder.lines(in: URL(fileURLWithPath: file)), NoteFolder(root: URL(fileURLWithPath: folder)).days(), stamp)
    }

    func lines(on day: String) async -> [LogLine] {
        day == todayKey ? today : await NoteFolder(root: URL(fileURLWithPath: vault)).lines(on: day)
    }

    func search(_ words: String) async -> [DayLines] {
        vault.isEmpty ? [] : await NoteFolder(root: URL(fileURLWithPath: vault)).search(words)
    }

    // ========================================================================
    //  用户的动作 → 命令。命令名与参数见 tests/contract/commands.json
    // ========================================================================
    private func change(_ field: String, _ cmd: String, _ args: [String: Any] = [:]) {
        awaiting[field] = bridge.send(cmd, args)
    }

    /// 刚改的这一项，引擎是否还没执行到。
    func isSaving(_ field: String) -> Bool { awaiting[field] != nil }

    func setMuted(_ on: Bool) {
        muted = on
        change("muted", on ? "pause" : "resume")
        showPhase()
    }

    func setSpeakerGate(_ on: Bool) { speakerOn = on; change("speaker_gate", "speaker_gate", ["on": on]) }
    func setVault(_ path: String) { bridge.send("set_vault", ["path": path]) }

    // 空字符串 = 跟随系统；辅语言的空字符串 = 没有
    func setTimezone(_ tz: String) { cfgTimezone = tz; change("timezone", "set_timezone", ["tz": tz]) }
    func setPrimaryLang(_ v: String) { cfgPrimaryLang = v; change("primary_language", "set_language", ["primary": v]) }
    func setSecondaryLang(_ v: String) { cfgSecondaryLang = v; change("secondary_language", "set_language", ["secondary": v]) }

    /// 引擎会整理格式(去掉空行、合并重复)，存好后 cfgKeywords 换成整理过的内容。
    func saveKeywords(_ text: String) { cfgKeywords = text; change("keywords", "save_keywords", ["text": text]) }
    func saveParams(_ values: [String: Double]) {
        cfgParams.merge(values) { $1 }
        change("params", "set_params", values)
    }

    func isUsing(_ model: ModelItem) -> Bool { model.id == modelID && model.state == .downloaded }

    var isDownloading: Bool { models.contains { if case .downloading = $0.state { true } else { false } } }

    func downloadModel(_ id: String) {
        guard !isDownloading else { return }            // 引擎一次只下一个
        modelNote = nil
        showModel(id, .downloading(0))
        change("model", "model_download", ["id": id])
    }

    func cancelDownload() { change("model", "model_cancel") }

    func useModel(_ id: String) {
        modelID = id
        change("model", "model_use", ["id": id])
    }

    func deleteModel(_ id: String) {
        guard id != modelID else { return }             // 正在用的不删
        showModel(id, .notDownloaded)
        change("model", "model_delete", ["id": id])
    }

    private func showModel(_ id: String, _ state: ModelState) {
        if let i = models.firstIndex(where: { $0.id == id }) { models[i].state = state }
    }

    func openConfig() { bridge.send("open_config") }
    func checkUpdate() { update = .checking; change("update", "check_update") }

    func applyHotPatch() {
        var next = updateInfo
        next.stage = .downloading
        next.pct = 0
        next.error = ""
        updateInfo = next
        change("update", "apply_hot_patch")
    }

    func applyAppUpdate() {
        var next = updateInfo
        next.stage = .downloading
        next.pct = 0
        next.error = ""
        updateInfo = next
        change("update", "apply_app_update")
    }

    func cancelUpdate() { change("update", "cancel_update") }
}

private extension UpdateState {
    init(_ u: EngineState.Update) {
        if u.mode == "force" {
            self = .forced(u.latest)
        } else if u.checking {
            self = .checking
        } else if u.mode == "hot_patch", !u.patch_available.isEmpty {
            self = .hotPatch(u.patch_available)
        } else if let latest = u.latest, !latest.isEmpty {
            self = .available(latest)
        } else if u.failed {
            self = .failed
        } else if u.checked {
            self = .upToDate
        } else {
            self = .unchecked
        }
    }
}

private extension UpdateInfo {
    init(_ u: EngineState.Update) {
        self.init(
            mode: u.mode,
            latest: u.latest,
            patchID: u.patch_id,
            patchAvailable: u.patch_available,
            patchNotes: u.patch_notes,
            appNotes: u.app_notes,
            forceTitle: u.force_title,
            forceMessage: u.force_message,
            stage: UpdateStage(rawValue: u.stage) ?? .idle,
            pct: u.pct,
            error: u.error,
            canSelfUpdate: u.can_self_update,
            selfUpdateNote: u.self_update_note,
            releaseURL: u.release_url
        )
    }
}
