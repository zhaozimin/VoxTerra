import Foundation
import SwiftUI
import AppKit
import AVFoundation

/*
 * [INPUT]: 依赖 Foundation/SwiftUI/AppKit/AVFoundation；拉起独立子进程 batch_worker.py、
 *          轮询 batch_state.json、读写 vault/.meta 下各日 session.json、监听 NSWorkspace.didMountNotification
 * [OUTPUT]: 对外 @MainActor WorkshopEngine(ObservableObject) 及离线会话/说话人/切片/声纹联系人数据模型
 * [POS]: mac/YanRang 的离线工坊与声纹名录中枢(进程 B 桥接层)，与实时麦引擎 Engine 物理隔离
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

struct BatchClipItem: Identifiable, Equatable {
    let id: String
    let clipPath: String
    let relStart: Double
    let duration: Double
    let score: Double
}

struct BatchSpeakerCard: Identifiable, Equatable {
    let id: String              // "me" / "contact:xxxx" / "cluster:A" / "ambient"
    let label: String           // "我" / "老王" / "说话人 A"
    let isSelf: Bool
    let hidden: Bool
    let turnCount: Int
    let durationSec: Double
    let clips: [BatchClipItem]
}

struct BatchSessionSummary: Identifiable, Equatable {
    let id: String              // "YYYY-MM-DD"
    let dateKey: String
    let fileCount: Int
    let rawDurationSec: Double
    let speechDurationSec: Double
    let anchorLocked: Bool
    let anchorReason: String
    let overlapMerged: Int
    let liveOnlyKept: Int
    let offlineOtherAdded: Int
    let totalRendered: Int
    let sourceDeleted: Bool
    let speakers: [BatchSpeakerCard]
}

struct EnrolledSpeaker: Identifiable, Equatable, Decodable {
    let id: String
    let name: String
    let role: String
    let note: String
    let updated_at: Double
    let sample_count: Int
}

private struct BatchStateDTO: Decodable {
    let running: Bool?
    let stage: String?
    let pct: Double?
    let detail: String?
    let err: String?
    let heartbeat: Double?
}

@MainActor
final class WorkshopEngine: NSObject, ObservableObject, AVAudioPlayerDelegate {
    // —— 运行中批处理状态 ——
    @Published var isRunning = false
    @Published var stage = ""
    @Published var progress = 0.0
    @Published var detail = ""
    @Published var lastError = ""
    @Published var noticeBanner = ""

    // —— 配置偏好（持久化于 UserDefaults） ——
    @Published var boundVolumeName: String = UserDefaults.standard.string(forKey: "yr_usb_volume") ?? "" {
        didSet { UserDefaults.standard.set(boundVolumeName, forKey: "yr_usb_volume") }
    }
    @Published var autoImportUSB: Bool = UserDefaults.standard.object(forKey: "yr_usb_auto") as? Bool ?? true {
        didSet { UserDefaults.standard.set(autoImportUSB, forKey: "yr_usb_auto") }
    }
    /// 手动拖入/选本地文件时默认保留原件，防止误删用户视频/项目素材；U 盘自动导入的 Inbox 副本始终按 D4 自动清理。
    @Published var deleteSourceAfterCommit: Bool = UserDefaults.standard.object(forKey: "yr_d4_delete_manual") as? Bool ?? false {
        didSet { UserDefaults.standard.set(deleteSourceAfterCommit, forKey: "yr_d4_delete_manual") }
    }
    @Published var useLiveAnchor: Bool = UserDefaults.standard.object(forKey: "yr_live_anchor") as? Bool ?? true {
        didSet { UserDefaults.standard.set(useLiveAnchor, forKey: "yr_live_anchor") }
    }

    // —— 数据视图 ——
    @Published var sessions: [BatchSessionSummary] = []
    @Published var selectedDateKey: String = ""
    @Published var contacts: [EnrolledSpeaker] = []
    @Published var mountedVolumes: [String] = []
    @Published var modelsReady = false
    @Published var sensevoiceReady = false
    @Published var sensevoiceDownloading = false
    @Published var sensevoicePct = 0.0
    @Published var activeAsrModelID = "turbo"        // "turbo" | "sensevoice" | "small" | "base" | "tiny"
    @Published var playingClipPath: String? = nil

    // —— 麦克风现场录制声纹状态（原生 AVAudioEngine 采集 + CAM++/ECAPA 一录双通） ——
    @Published var micEnrolling = false
    @Published var micEnrollName = "我"
    @Published var micEnrollPhase = ""
    @Published var micEnrollProgress = 0.0
    @Published var micEnrollVoiced = 0.0
    @Published var micEnrollTarget = 20.0
    @Published var micEnrollLevel = 0.0        // 0...1 实时音量电平条
    @Published var micPermissionDenied = false

    private var vaultPath: String = ""
    private var workerProcess: Process?
    private var micRecorder: NativeMicRecorder?
    private var pollTimer: Timer?
    private var player: AVAudioPlayer?
    private var mountObserver: NSObjectProtocol?
    private var unmountObserver: NSObjectProtocol?

    private nonisolated static let audioExts: Set<String> = ["mp3", "mp4", "m4a", "wav", "flac", "aac", "ogg", "mov"]

    private var dataDir: URL {
        if let env = ProcessInfo.processInfo.environment["VOICELOG_DATA_DIR"], !env.isEmpty {
            return URL(fileURLWithPath: (env as NSString).expandingTildeInPath)
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/VoiceLog")
    }

    private var inboxDir: URL { dataDir.appendingPathComponent("inbox") }
    private var batchStateURL: URL { dataDir.appendingPathComponent("batch_state.json") }

    /// 统一解析离线引擎可执行入口：
    ///   ① 成品打包态(.app 内嵌 Contents/MacOS/VoiceLog) → 直接以 `--batch-worker` 调度，零外部 Python / 零脚本路径；
    ///   ② 源码开发态 → 使用 VOICELOG_PYTHON 或 ~/voicelog-venv + 仓库内相对路径 voicelog/batch_worker.py。
    private func resolveWorkerCommand(_ subargs: [String]) -> (exe: String, args: [String])? {
        let fm = FileManager.default
        let bundled = Bundle.main.bundleURL.appendingPathComponent("Contents/MacOS/VoiceLog").path
        if fm.isExecutableFile(atPath: bundled) {
            return (bundled, ["--batch-worker"] + subargs)
        }
        let env = ProcessInfo.processInfo.environment
        let py: String = {
            if let p = env["VOICELOG_PYTHON"], fm.isExecutableFile(atPath: p) { return p }
            let venv = fm.homeDirectoryForCurrentUser.appendingPathComponent("voicelog-venv/bin/python").path
            if fm.isExecutableFile(atPath: venv) { return venv }
            return "/usr/bin/python3"
        }()
        let script: String? = {
            if let s = env["VOICELOG_BATCH_WORKER"], fm.fileExists(atPath: s) { return s }
            let sibling = Bundle.main.bundleURL
                .deletingLastPathComponent()
                .deletingLastPathComponent()
                .appendingPathComponent("voicelog/batch_worker.py").path
            if fm.fileExists(atPath: sibling) { return sibling }
            return nil
        }()
        guard let script else { return nil }
        return (py, [script] + subargs)
    }

    var currentSession: BatchSessionSummary? {
        sessions.first(where: { $0.dateKey == selectedDateKey }) ?? sessions.first
    }

    override init() {
        super.init()
        refreshMountedVolumes()
        checkModelsReady()
        installVolumeWatchers()
        reloadBatchState()
        refreshContacts()
    }

    deinit {
        pollTimer?.invalidate()
        if let o = mountObserver { NSWorkspace.shared.notificationCenter.removeObserver(o) }
        if let o = unmountObserver { NSWorkspace.shared.notificationCenter.removeObserver(o) }
    }

    func attachVault(_ vault: String) {
        let clean = (vault as NSString).expandingTildeInPath
        guard !clean.isEmpty, clean != vaultPath else { return }
        vaultPath = clean
        reloadSessions()
    }

    func checkModelsReady() {
        let fm = FileManager.default
        let dir = dataDir.appendingPathComponent("models/diarize")
        let seg = dir.appendingPathComponent("sherpa-onnx-pyannote-segmentation-3-0/model.int8.onnx")
        let emb = dir.appendingPathComponent("3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx")
        modelsReady = fm.fileExists(atPath: seg.path) && fm.fileExists(atPath: emb.path)

        let svRoot = dataDir.appendingPathComponent("models/sensevoice-small")
        sensevoiceReady = Self.hasSenseVoiceWeights(svRoot)
        reloadActiveAsrModelFromConfig()
    }

    private static func hasSenseVoiceWeights(_ dir: URL) -> Bool {
        let fm = FileManager.default
        guard let items = try? fm.contentsOfDirectory(at: dir, includingPropertiesForKeys: [.isDirectoryKey, .fileSizeKey]) else {
            return false
        }
        var hasTokens = false, hasOnnx = false
        for u in items {
            let rv = try? u.resourceValues(forKeys: [.isDirectoryKey, .fileSizeKey])
            if rv?.isDirectory == true {
                if hasSenseVoiceWeights(u) { return true }
                continue
            }
            if u.lastPathComponent == "tokens.txt" { hasTokens = true }
            if u.lastPathComponent.hasPrefix("model") && u.lastPathComponent.hasSuffix(".onnx") && (rv?.fileSize ?? 0) >= 50_000_000 {
                hasOnnx = true
            }
        }
        return hasTokens && hasOnnx
    }

    func reloadActiveAsrModelFromConfig() {
        let cfgURL = dataDir.appendingPathComponent("config.yaml")
        guard let text = try? String(contentsOf: cfgURL, encoding: .utf8) else { return }
        func readKey(_ key: String) -> String? {
            for line in text.split(separator: "\n") {
                let s = line.trimmingCharacters(in: .whitespaces)
                guard s.hasPrefix("\(key):") else { continue }
                let val = s.dropFirst(key.count + 1).trimmingCharacters(in: .whitespacesAndNewlines)
                    .trimmingCharacters(in: CharacterSet(charactersIn: "\"'"))
                if !val.isEmpty { return val }
            }
            return nil
        }
        let chosen = readKey("asr_model") ?? readKey("model") ?? ""
        if chosen.contains("sensevoice") { activeAsrModelID = "sensevoice" }
        else if chosen.contains("turbo") || chosen == "auto" { activeAsrModelID = "turbo" }
        else if chosen.contains("small") { activeAsrModelID = "small" }
        else if chosen.contains("base") { activeAsrModelID = "base" }
        else if chosen.contains("tiny") { activeAsrModelID = "tiny" }
    }

    var activeAsrDisplayName: String {
        switch activeAsrModelID {
        case "sensevoice": return "轻量快速（SenseVoice）"
        case "turbo": return "标准推荐（Whisper Turbo）"
        case "small": return "Whisper Small"
        case "base": return "Whisper Base"
        case "tiny": return "Whisper Tiny"
        default: return activeAsrModelID
        }
    }

    func downloadSenseVoice(onDone: (() -> Void)? = nil) {
        guard !sensevoiceDownloading else { return }
        guard let cmd = resolveWorkerCommand(["ensure-sensevoice"]) else {
            lastError = "未找到内置离线引擎，请重新安装言壤。"
            return
        }
        sensevoiceDownloading = true
        sensevoicePct = 0.0
        lastError = ""
        let p = Process()
        p.executableURL = URL(fileURLWithPath: cmd.exe)
        p.arguments = cmd.args
        let outPipe = Pipe(), errPipe = Pipe()
        p.standardOutput = outPipe
        p.standardError = errPipe
        outPipe.fileHandleForReading.readabilityHandler = { [weak self] h in
            let chunk = h.availableData
            guard !chunk.isEmpty, let str = String(data: chunk, encoding: .utf8) else { return }
            for raw in str.split(separator: "\n") {
                guard let d = raw.data(using: .utf8),
                      let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
                      let pct = obj["pct"] as? Double else { continue }
                Task { @MainActor [weak self] in self?.sensevoicePct = min(1.0, pct / 100.0) }
            }
        }
        p.terminationHandler = { [weak self] proc in
            outPipe.fileHandleForReading.readabilityHandler = nil
            let errText = String(data: errPipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
            Task { @MainActor [weak self] in
                guard let self else { return }
                self.sensevoiceDownloading = false
                self.checkModelsReady()
                if proc.terminationStatus == 0 {
                    self.sensevoicePct = 1.0
                    self.noticeBanner = "轻量快速模型已下载就绪，可点「使用」切换。"
                    onDone?()
                } else if !errText.isEmpty {
                    self.lastError = errText.trimmingCharacters(in: .whitespacesAndNewlines)
                }
            }
        }
        try? p.run()
    }

    func downloadDiarizeModels() {
        noticeBanner = "正在下载离线多人分声组件（约 30 MB）…"
        runQuickWorker(["ensure-models"]) { [weak self] ok, out in
            guard let self else { return }
            self.checkModelsReady()
            if ok { self.noticeBanner = "离线多人分声组件已就绪。" }
            else { self.lastError = out }
        }
    }

    func selectAsrModel(_ id: String, engine: Engine) {
        runQuickWorker(["set-model", id]) { [weak self] ok, err in
            guard let self else { return }
            if ok {
                self.activeAsrModelID = id
                if id != "sensevoice" {
                    engine.useModel(id)
                } else {
                    engine.refreshLocalModels(activeFilename: "sensevoice-small")
                }
                self.noticeBanner = "已切换语音模型为「\(self.activeAsrDisplayName)」。"
            } else {
                self.lastError = err
            }
        }
    }

    func deleteSenseVoice(engine: Engine) {
        guard activeAsrModelID != "sensevoice" else { return }
        let svRoot = dataDir.appendingPathComponent("models/sensevoice-small")
        try? FileManager.default.removeItem(at: svRoot)
        checkModelsReady()
        engine.refreshLocalModels()
    }

    // ========================================================================
    //  U 盘卷标监听（睡前插盘自动拷入 Inbox → 提示可安全拔盘 → 自动开跑）
    // ========================================================================
    func refreshMountedVolumes() {
        let keys: [URLResourceKey] = [.volumeNameKey, .volumeIsRemovableKey, .volumeIsEjectableKey, .volumeIsInternalKey]
        let urls = FileManager.default.mountedVolumeURLs(includingResourceValuesForKeys: keys, options: [.skipHiddenVolumes]) ?? []
        var names: [String] = []
        for u in urls {
            let rv = try? u.resourceValues(forKeys: Set(keys))
            let isExternal = (rv?.volumeIsRemovable == true) || (rv?.volumeIsEjectable == true) || (rv?.volumeIsInternal == false)
            if isExternal, let name = rv?.volumeName, !name.isEmpty {
                names.append(name)
            }
        }
        mountedVolumes = names.sorted()
    }

    private func installVolumeWatchers() {
        let nc = NSWorkspace.shared.notificationCenter
        mountObserver = nc.addObserver(forName: NSWorkspace.didMountNotification, object: nil, queue: .main) { [weak self] note in
            Task { @MainActor [weak self] in
                guard let self else { return }
                self.refreshMountedVolumes()
                guard self.autoImportUSB, !self.boundVolumeName.isEmpty,
                      let url = note.userInfo?[NSWorkspace.volumeURLUserInfoKey] as? URL else { return }
                let volName = url.lastPathComponent
                if volName.caseInsensitiveCompare(self.boundVolumeName) == .orderedSame {
                    self.importFromVolume(url)
                }
            }
        }
        unmountObserver = nc.addObserver(forName: NSWorkspace.didUnmountNotification, object: nil, queue: .main) { [weak self] _ in
            Task { @MainActor [weak self] in self?.refreshMountedVolumes() }
        }
    }

    func scanBoundVolumeNow() {
        guard !boundVolumeName.isEmpty else {
            noticeBanner = "请先在上方选择或输入要绑定的录音 U 盘名称。"
            return
        }
        let volURL = URL(fileURLWithPath: "/Volumes").appendingPathComponent(boundVolumeName)
        guard FileManager.default.fileExists(atPath: volURL.path) else {
            noticeBanner = "未检测到已挂载的卷「\(boundVolumeName)」，请插上录音笔/U 盘后再试。"
            return
        }
        importFromVolume(volURL)
    }

    private nonisolated static func copyNewAudioFiles(from volumeURL: URL, to inboxDir: URL) -> [URL] {
        let fm = FileManager.default
        try? fm.createDirectory(at: inboxDir, withIntermediateDirectories: true)
        let importedKey = "yr_usb_imported_v1"
        var seen = Set(UserDefaults.standard.stringArray(forKey: importedKey) ?? [])
        var copied: [URL] = []

        if let enumerator = fm.enumerator(
            at: volumeURL,
            includingPropertiesForKeys: [.isRegularFileKey, .fileSizeKey, .contentModificationDateKey],
            options: [.skipsHiddenFiles, .skipsPackageDescendants]
        ) {
            while let f = enumerator.nextObject() as? URL {
                let ext = f.pathExtension.lowercased()
                guard Self.audioExts.contains(ext) else { continue }
                let rv = try? f.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey, .contentModificationDateKey])
                guard rv?.isRegularFile == true, let size = rv?.fileSize, size > 4096 else { continue }
                let sig = "\(f.lastPathComponent)|\(size)|\(Int(rv?.contentModificationDate?.timeIntervalSince1970 ?? 0))"
                if seen.contains(sig) { continue }
                let dst = inboxDir.appendingPathComponent(f.lastPathComponent)
                let finalDst = fm.fileExists(atPath: dst.path)
                    ? inboxDir.appendingPathComponent("\(Int(Date().timeIntervalSince1970))_\(f.lastPathComponent)")
                    : dst
                do {
                    try fm.copyItem(at: f, to: finalDst)
                    if let attrs = try? fm.attributesOfItem(atPath: f.path) {
                        var keep: [FileAttributeKey: Any] = [:]
                        if let m = attrs[.modificationDate] { keep[.modificationDate] = m }
                        if let c = attrs[.creationDate] { keep[.creationDate] = c }
                        try? fm.setAttributes(keep, ofItemAtPath: finalDst.path)
                    }
                    seen.insert(sig)
                    copied.append(finalDst)
                } catch {
                    continue
                }
            }
        }
        UserDefaults.standard.set(Array(seen.suffix(500)), forKey: importedKey)
        return copied
    }

    private func importFromVolume(_ volumeURL: URL) {
        noticeBanner = "正在扫描「\(volumeURL.lastPathComponent)」中的新增录音…"
        let dstDir = inboxDir
        Task.detached { [weak self] in
            let importedFiles = Self.copyNewAudioFiles(from: volumeURL, to: dstDir)
            await MainActor.run { [weak self] in
                guard let self else { return }
                if importedFiles.isEmpty {
                    self.noticeBanner = "「\(volumeURL.lastPathComponent)」里没有新的未处理录音。"
                } else {
                    self.noticeBanner = "已安全导入 \(importedFiles.count) 个录音到本地缓冲，现在可以安全拔下 U 盘充电；已自动开始离线转写。"
                    // 拷贝进本地 Inbox 的副本默认启用 D4 落盘后自动清理
                    self.startBatchRun(files: importedFiles, forceDeleteInboxCopy: true)
                }
            }
        }
    }

    // ========================================================================
    //  手动选文件 / 拖拽运行离线转写
    // ========================================================================
    func pickFilesAndRun() {
        let panel = NSOpenPanel()
        panel.title = "选择要离线转写与声纹分离的音频文件（MP3/MP4/WAV/M4A）"
        panel.allowsMultipleSelection = true
        panel.canChooseDirectories = false
        panel.canChooseFiles = true
        if panel.runModal() == .OK, !panel.urls.isEmpty {
            importLocalCopiesAndRun(urls: panel.urls)
        }
    }

    func handleDroppedURLs(_ urls: [URL]) {
        let valid = urls.filter { Self.audioExts.contains($0.pathExtension.lowercased()) }
        guard !valid.isEmpty else {
            noticeBanner = "请拖入 MP3、MP4、M4A、WAV 或 FLAC 音频文件。"
            return
        }
        importLocalCopiesAndRun(urls: valid)
    }

    /// 若用户勾选 D4「转完即删」，默认先在原位操作还是拷入 Inbox？
    /// 为防误删用户桌面测试文件：直接处理用户拖入的原文件时遵守 deleteSourceAfterCommit 开关；
    /// 仅 U 盘自动导入走 Inbox 拷贝再删副本。
    private func importLocalCopiesAndRun(urls: [URL]) {
        startBatchRun(files: urls, forceDeleteInboxCopy: false)
    }

    func startBatchRun(files: [URL], forceDeleteInboxCopy: Bool) {
        guard !isRunning else {
            noticeBanner = "正在转写录音中，请等待当前任务完成。"
            return
        }
        var subargs: [String] = []
        if !vaultPath.isEmpty { subargs += ["--vault", vaultPath] }
        subargs += ["run"] + files.map(\.path)
        if forceDeleteInboxCopy || deleteSourceAfterCommit { subargs.append("--delete-source") }
        if !useLiveAnchor { subargs.append("--no-anchor") }
        subargs.append("--quiet")

        guard let cmd = resolveWorkerCommand(subargs) else {
            lastError = "未找到内置离线引擎，请重新安装言壤。"
            return
        }
        isRunning = true
        stage = "starting"
        progress = 0.02
        detail = "正在准备转写（共 \(files.count) 个文件）…"
        lastError = ""

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: cmd.exe)
        proc.arguments = cmd.args
        let errPipe = Pipe()
        proc.standardError = errPipe
        proc.standardOutput = Pipe()
        proc.terminationHandler = { [weak self] p in
            let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
            let errText = String(data: errData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            Task { @MainActor [weak self] in
                guard let self else { return }
                self.workerProcess = nil
                self.stopPolling()
                self.isRunning = false
                if p.terminationStatus == 0 {
                    self.stage = "done"
                    self.progress = 1.0
                    self.detail = "录音转写完成，已写入当天笔记"
                    self.noticeBanner = "转写完成！已自动合并到对应日期的笔记中，下方可试听片段并备注说话人姓名。"
                } else if !errText.isEmpty {
                    self.lastError = errText.components(separatedBy: "\n").last ?? errText
                } else {
                    self.lastError = "离线进程退出（状态码 \(p.terminationStatus)）"
                }
                self.checkModelsReady()
                self.reloadSessions()
                self.refreshContacts()
            }
        }
        do {
            try proc.run()
            workerProcess = proc
            startPolling()
        } catch {
            isRunning = false
            lastError = "启动离线进程失败：\(error.localizedDescription)"
        }
    }

    func cancelBatchRun() {
        if workerProcess?.isRunning == true {
            workerProcess?.terminate()
            noticeBanner = "已中止当前任务，已完成的窗口进度已保留在断点检查点中，下次可秒级续跑。"
        }
    }

    private func startPolling() {
        stopPolling()
        pollTimer = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in
            Task { @MainActor [weak self] in self?.reloadBatchState() }
        }
    }

    private func stopPolling() {
        pollTimer?.invalidate()
        pollTimer = nil
    }

    func reloadBatchState() {
        guard let d = try? Data(contentsOf: batchStateURL),
              let s = try? JSONDecoder().decode(BatchStateDTO.self, from: d) else { return }
        let alive = (s.running == true) && (Date().timeIntervalSince1970 - (s.heartbeat ?? 0) < 30)
        if workerProcess == nil { isRunning = alive }
        if let st = s.stage { stage = st }
        if let p = s.pct { progress = p }
        if let dt = s.detail, !dt.isEmpty { detail = dt }
        if let e = s.err, !e.isEmpty { lastError = e }
    }

    // ========================================================================
    //  会话读取 / 3 秒黄金切片试听 / 改名入库 / 隐藏路人
    // ========================================================================
    func reloadSessions() {
        guard !vaultPath.isEmpty else { sessions = []; return }
        let meta = URL(fileURLWithPath: vaultPath).appendingPathComponent(".meta")
        guard let items = try? FileManager.default.contentsOfDirectory(at: meta, includingPropertiesForKeys: nil) else {
            sessions = []
            return
        }
        var loaded: [BatchSessionSummary] = []
        for u in items where u.lastPathComponent.hasSuffix(".session.json") {
            guard let data = try? Data(contentsOf: u),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let dk = obj["date_key"] as? String else { continue }

            let filesObj = obj["files"] as? [String: [String: Any]] ?? [:]
            var rawSec = 0.0, spkSec = 0.0
            var anchorLocked = false
            var anchorReason = ""
            var anyDeleted = false
            for f in filesObj.values {
                rawSec += (f["raw_duration_sec"] as? Double) ?? 0
                spkSec += (f["speech_duration_sec"] as? Double) ?? 0
                if (f["source_deleted"] as? Bool) == true { anyDeleted = true }
                if let ac = f["anchor_calibration"] as? [String: Any] {
                    if (ac["locked"] as? Bool) == true { anchorLocked = true }
                    if anchorReason.isEmpty, let r = ac["reason"] as? String { anchorReason = r }
                }
            }

            let stats = obj["merge_stats"] as? [String: Any] ?? [:]
            let speakersObj = obj["speakers"] as? [String: [String: Any]] ?? [:]
            var cards: [BatchSpeakerCard] = []
            for (sid, info) in speakersObj {
                let rawClips = info["clips"] as? [[String: Any]] ?? []
                let clips: [BatchClipItem] = rawClips.enumerated().compactMap { idx, c in
                    guard let cp = c["clip_path"] as? String, FileManager.default.fileExists(atPath: cp) else { return nil }
                    return BatchClipItem(
                        id: "\(sid)-\(idx)",
                        clipPath: cp,
                        relStart: (c["rel_start"] as? Double) ?? 0,
                        duration: (c["duration"] as? Double) ?? 0,
                        score: (c["score"] as? Double) ?? 0
                    )
                }
                cards.append(
                    BatchSpeakerCard(
                        id: sid,
                        label: (info["label"] as? String) ?? sid,
                        isSelf: (info["is_self"] as? Bool) ?? (sid == "me"),
                        hidden: (info["hidden"] as? Bool) ?? false,
                        turnCount: (info["turn_count"] as? Int) ?? 0,
                        durationSec: (info["duration_sec"] as? Double) ?? 0,
                        clips: clips
                    )
                )
            }
            // 排序：我置顶 → 未知待命名(cluster:)优先曝光 → 已知熟人 → 环境人声垫底
            cards.sort { a, b in
                func rank(_ c: BatchSpeakerCard) -> Int {
                    if c.isSelf { return 0 }
                    if c.id.hasPrefix("cluster:") && !c.hidden { return 1 }
                    if c.id.hasPrefix("contact:") && !c.hidden { return 2 }
                    if c.hidden { return 4 }
                    return 3
                }
                let ra = rank(a), rb = rank(b)
                return ra != rb ? ra < rb : a.durationSec > b.durationSec
            }

            loaded.append(
                BatchSessionSummary(
                    id: dk,
                    dateKey: dk,
                    fileCount: filesObj.count,
                    rawDurationSec: rawSec,
                    speechDurationSec: spkSec,
                    anchorLocked: anchorLocked,
                    anchorReason: anchorReason,
                    overlapMerged: (stats["overlap_merged"] as? Int) ?? 0,
                    liveOnlyKept: (stats["live_only_kept"] as? Int) ?? 0,
                    offlineOtherAdded: (stats["offline_other_added"] as? Int) ?? 0,
                    totalRendered: (stats["total_rendered"] as? Int) ?? 0,
                    sourceDeleted: anyDeleted,
                    speakers: cards
                )
            )
        }
        loaded.sort { $0.dateKey > $1.dateKey }
        sessions = loaded
        if selectedDateKey.isEmpty || !loaded.contains(where: { $0.dateKey == selectedDateKey }) {
            selectedDateKey = loaded.first?.dateKey ?? ""
        }
    }

    func togglePlayClip(_ path: String) {
        if playingClipPath == path {
            player?.stop()
            playingClipPath = nil
            return
        }
        player?.stop()
        do {
            let p = try AVAudioPlayer(contentsOf: URL(fileURLWithPath: path))
            p.delegate = self
            p.play()
            player = p
            playingClipPath = path
        } catch {
            noticeBanner = "试听切片失败：\(error.localizedDescription)"
        }
    }

    nonisolated func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        Task { @MainActor [weak self] in self?.playingClipPath = nil }
    }

    func renameSpeaker(dateKey: String, fromID: String, toName: String, asSelf: Bool = false) {
        let clean = toName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty else { return }
        var subargs: [String] = []
        if !vaultPath.isEmpty { subargs += ["--vault", vaultPath] }
        subargs += ["rename", "--date", dateKey, "--from", fromID, "--to", clean]
        if asSelf { subargs.append("--as-self") }
        runQuickWorker(subargs) { [weak self] ok, err in
            guard let self else { return }
            if ok {
                self.noticeBanner = asSelf ? "已归为「我」，\(dateKey).md 已同步更新。" : "已备注为「\(clean)」并记住 TA 的声音，\(dateKey).md 已刷新。"
                self.reloadSessions()
                self.refreshContacts()
            } else {
                self.lastError = err
            }
        }
    }

    func toggleHideSpeaker(dateKey: String, speakerID: String, currentlyHidden: Bool) {
        var subargs: [String] = []
        if !vaultPath.isEmpty { subargs += ["--vault", vaultPath] }
        subargs += ["hide", "--date", dateKey, "--speaker", speakerID]
        if currentlyHidden { subargs.append("--unhide") }
        runQuickWorker(subargs) { [weak self] ok, err in
            guard let self else { return }
            if ok {
                self.noticeBanner = currentlyHidden ? "已恢复显示该说话人。" : "已隐藏该路人/环境人声。"
                self.reloadSessions()
            } else {
                self.lastError = err
            }
        }
    }

    // ========================================================================
    //  声纹名录管理（我 + 常联系人）
    // ========================================================================
    func refreshContacts() {
        runQuickWorker(["speakers"]) { [weak self] ok, output in
            guard let self, ok, let data = output.data(using: .utf8),
                  let list = try? JSONDecoder().decode([EnrolledSpeaker].self, from: data) else { return }
            self.contacts = list
        }
    }

    func enrollSelfFromAudioPicker() {
        let panel = NSOpenPanel()
        panel.title = "选择一段 15–30 秒清晰本人语音，录入我的声音"
        panel.allowsMultipleSelection = false
        panel.canChooseFiles = true
        guard panel.runModal() == .OK, let url = panel.url else { return }
        noticeBanner = "正在分析你的声音特征…"
        runQuickWorker(["enroll-self", url.path]) { [weak self] ok, out in
            guard let self else { return }
            if ok {
                self.noticeBanner = "已录入「我」的声音，后续录音将自动识别你本人。"
                self.refreshContacts()
            } else {
                self.lastError = out
            }
        }
    }

    func openMicPrivacySettings() {
        if let u = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone") {
            NSWorkspace.shared.open(u)
        }
    }

    func startMicEnroll(name: String = "我", seconds: Double = 20.0) {
        guard !micEnrolling else { return }
        let cleanName = name.trimmingCharacters(in: .whitespacesAndNewlines)
        let targetName = cleanName.isEmpty ? "我" : cleanName
        lastError = ""
        noticeBanner = ""
        micPermissionDenied = false

        Task { @MainActor [weak self] in
            guard let self else { return }
            let status = AVCaptureDevice.authorizationStatus(for: .audio)
            let granted: Bool
            switch status {
            case .authorized:
                granted = true
            case .notDetermined:
                granted = await AVCaptureDevice.requestAccess(for: .audio)
            default:
                granted = false
            }
            guard granted else {
                self.micPermissionDenied = true
                self.lastError = "未获得麦克风权限：请在「系统设置 → 隐私与安全性 → 麦克风」中允许言壤。"
                return
            }
            self.beginNativeMicCapture(targetName: targetName, seconds: seconds)
        }
    }

    private func beginNativeMicCapture(targetName: String, seconds: Double) {
        micEnrolling = true
        micEnrollName = targetName
        micEnrollPhase = "recording"
        micEnrollProgress = 0.0
        micEnrollVoiced = 0.0
        micEnrollTarget = seconds
        micEnrollLevel = 0.0

        let recorder = NativeMicRecorder(
            targetSeconds: seconds,
            floorDbfs: -45.0,
            onProgress: { [weak self] voiced, level in
                Task { @MainActor [weak self] in
                    guard let self, self.micEnrolling else { return }
                    self.micEnrollVoiced = voiced
                    self.micEnrollProgress = min(1.0, voiced / max(1.0, seconds))
                    self.micEnrollLevel = level
                }
            },
            onFinish: { [weak self] wavURL in
                Task { @MainActor [weak self] in
                    guard let self else {
                        try? FileManager.default.removeItem(at: wavURL)
                        return
                    }
                    self.micRecorder = nil
                    self.micEnrollPhase = "extracting"
                    self.micEnrollLevel = 0.0
                    var subargs = ["enroll-self", wavURL.path, "--name", targetName]
                    if targetName == "我" { subargs.append("--sync-ecapa") }
                    self.runQuickWorker(subargs) { [weak self] ok, out in
                        try? FileManager.default.removeItem(at: wavURL)
                        guard let self else { return }
                        self.micEnrolling = false
                        if ok {
                            if targetName == "我" {
                                self.noticeBanner = "录制完成：已记住你的声音，实时录音与导入录音均可自动识别！"
                            } else {
                                self.noticeBanner = "录制完成：已记住「\(targetName)」的声音，今后交谈将自动标出姓名。"
                            }
                            self.refreshContacts()
                        } else {
                            self.lastError = out.trimmingCharacters(in: .whitespacesAndNewlines)
                        }
                    }
                }
            },
            onError: { [weak self] msg in
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    self.micRecorder = nil
                    self.micEnrolling = false
                    self.lastError = msg
                }
            }
        )

        do {
            try recorder.start()
            micRecorder = recorder
        } catch {
            micEnrolling = false
            lastError = "启动麦克风采集失败：\(error.localizedDescription)"
        }
    }

    func cancelMicEnroll() {
        micRecorder?.cancel()
        micRecorder = nil
        micEnrolling = false
        micEnrollLevel = 0.0
    }

    func renameContact(id: String, to newName: String) {
        let clean = newName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty else { return }
        runQuickWorker(["rename-contact", "--id", id, "--to", clean]) { [weak self] ok, err in
            if ok { self?.refreshContacts() } else { self?.lastError = err }
        }
    }

    func deleteContact(id: String) {
        runQuickWorker(["delete-speaker", "--id", id]) { [weak self] ok, err in
            if ok { self?.refreshContacts() } else { self?.lastError = err }
        }
    }

    func openDayNote(_ dateKey: String) {
        guard !vaultPath.isEmpty else { return }
        let url = URL(fileURLWithPath: vaultPath).appendingPathComponent("\(dateKey).md")
        NSWorkspace.shared.open(url)
    }

    private func runQuickWorker(_ subargs: [String], completion: @escaping @MainActor (Bool, String) -> Void) {
        guard let cmd = resolveWorkerCommand(subargs) else {
            completion(false, "未找到内置离线引擎，请重新安装言壤。")
            return
        }
        Task.detached {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: cmd.exe)
            p.arguments = cmd.args
            let outPipe = Pipe(), errPipe = Pipe()
            p.standardOutput = outPipe
            p.standardError = errPipe
            do {
                try p.run()
                p.waitUntilExit()
                let out = String(data: outPipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
                let err = String(data: errPipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
                let ok = p.terminationStatus == 0
                await MainActor.run { completion(ok, ok ? out : (err.isEmpty ? out : err)) }
            } catch {
                await MainActor.run { completion(false, error.localizedDescription) }
            }
        }
    }
}
