import AVFoundation
import AppKit
import Combine
import SwiftUI

/*
 * [INPUT]: 依赖 Engine 的保存位置、模型状态与暂停开关；依赖 OfflineWorker 跑离线子命令、RecordingInbox 收录音、
 *          SessionReader 读转写概况、NativeMicRecorder 录朗读声；监听 NSWorkspace 的插盘通知
 * [OUTPUT]: 对外提供 @MainActor WorkshopEngine(ObservableObject)、EnrolledSpeaker、Enrollment
 * [POS]: 离线工坊与声纹名录两页的数据中枢：排队转写导入的录音，给说话人起名，登记声纹。与实时录音各跑各的进程
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

/// 声纹名录里的一个人，batch_worker speakers 的一项。
struct EnrolledSpeaker: Identifiable, Equatable, Decodable {
    let id: String
    let name: String
    let role: String            // self / contact
    let sample_count: Int
}

/// 正在用麦克风登记谁的声音。
struct Enrollment: Equatable {
    static let selfName = "我"      // 与 voiceprint_db.SELF_SPEAKER_NAME 相同

    let name: String
    let targetSec: Double
    var voicedSec = 0.0
    var level = 0.0                 // 0...1 实时音量
    var saving = false              // 读完了，正在算声纹
}

@MainActor
final class WorkshopEngine: NSObject, ObservableObject, AVAudioPlayerDelegate {
    // —— 正在转写 ——
    @Published private(set) var stage = ""
    @Published private(set) var progress = 0.0
    @Published private(set) var detail = ""
    @Published private(set) var waiting = 0             // 收件夹里还有几个没转写
    @Published private(set) var kept = 0                // 没能完整转成文字、挪到「保留」文件夹的有几个
    @Published var lastError = ""
    @Published var noticeBanner = ""

    @Published private(set) var importing = false       // 正在从外接盘拷录音

    // —— 偏好 ——
    @Published var boundVolumeName: String { didSet { defaults.set(boundVolumeName, forKey: "yr_usb_volume") } }
    @Published var autoImportUSB: Bool { didSet { defaults.set(autoImportUSB, forKey: "yr_usb_auto") } }
    /// 只管手动选的录音，默认保留原件；从 U 盘拷来的副本转写完总会清掉。
    @Published var deleteSourceAfterCommit: Bool { didSet { defaults.set(deleteSourceAfterCommit, forKey: "yr_d4_delete_manual") } }
    @Published var useLiveAnchor: Bool { didSet { defaults.set(useLiveAnchor, forKey: "yr_live_anchor") } }

    // —— 数据 ——
    @Published private(set) var sessions: [BatchSessionSummary] = []
    @Published var selectedDateKey = ""
    @Published private(set) var contacts: [EnrolledSpeaker] = []
    @Published private(set) var mountedVolumes: [String] = []
    @Published private(set) var playingClipPath: String?
    @Published private(set) var editing = false             // 正在改名或隐藏，改完再接受下一次
    @Published private(set) var preparing = false           // 正在下载分声组件
    @Published private(set) var enrollment: Enrollment?
    @Published var micPermissionDenied = false

    private let engine: Engine
    private let worker: OfflineWorker?
    private let inbox: RecordingInbox
    private let root: URL
    private let defaults: UserDefaults
    private let sessionReader = SessionReader()
    private var vault = ""
    private var workerPID: pid_t?
    private var cancelled = false
    private var quitting = false
    private var skipped = ""                // 起步时跳过了哪些录音，和这一批的结果一起告诉用户
    private var micRecorder: NativeMicRecorder?
    private var pausedForReading = false
    private var player: AVAudioPlayer?
    private var following: Set<AnyCancellable> = []

    private enum Source { case picked, inbox }
    @Published private var running: Source?             // 正在做哪一边的

    /// 手动选的录音，一批一批来，做完才划掉。应用中途退出，下次打开接着做。
    @Published private var batches: [[String]] { didSet { defaults.set(batches, forKey: "yr_batches") } }
    /// 用户中止过、或上次出了错：收件夹里剩下的等用户说继续再做，免得一打开就反复失败。
    private var held: Bool {
        get { defaults.bool(forKey: "yr_inbox_held") }
        set { defaults.set(newValue, forKey: "yr_inbox_held") }
    }

    init(engine: Engine, worker: OfflineWorker? = .find(), root: URL = dataFolder, defaults: UserDefaults = .standard) {
        self.engine = engine
        self.worker = worker
        self.root = root
        self.defaults = defaults
        inbox = RecordingInbox(folder: root.appendingPathComponent("inbox"), defaults: defaults)
        boundVolumeName = defaults.string(forKey: "yr_usb_volume") ?? ""
        autoImportUSB = defaults.object(forKey: "yr_usb_auto") as? Bool ?? true
        deleteSourceAfterCommit = defaults.bool(forKey: "yr_d4_delete_manual")
        useLiveAnchor = defaults.object(forKey: "yr_live_anchor") as? Bool ?? true
        batches = defaults.array(forKey: "yr_batches") as? [[String]] ?? []
        super.init()
        engine.$vault.removeDuplicates().sink { [weak self] vault in
            self?.vault = vault
            self?.reloadSessions()
        }.store(in: &following)
    }

    // ========================================================================
    //  应用启动与退出，由 AppDelegate 调用
    // ========================================================================
    func resume() {
        watchVolumes()
        refreshContacts()
        refreshInbox()
        if autoImportUSB, let volume = boundVolume { importRecordings(from: volume) }
        if let stray = strayWorker() { follow(stray) }
        // 模型就绪的那一刻开始做排着的录音：启动时已就绪、或刚下载好，都从这里起步
        engine.$modelReady.removeDuplicates().filter { $0 }.receive(on: DispatchQueue.main).sink { [weak self] _ in
            self?.startNext()
        }.store(in: &following)
    }

    /// 应用退出时，转写随之停下，不在后台悄悄占着电脑；没做完的下次打开接着做。
    func stop() {
        quitting = true
        if let workerPID { kill(workerPID, SIGTERM) }
    }

    // ========================================================================
    //  转写队列：先做用户手动选的，再做收件夹里的
    // ========================================================================
    private struct RunState: Decodable {        // batch_state.json，以 tests/contract/worker.json 的 state 为准
        let running: Bool, pid: pid_t, heartbeat: Double, files: [String], stage: String, pct: Double, detail: String
    }

    private struct RunResult: Decodable {
        struct Kept: Decodable { let source: String, reason: String }
        let detail: String, warnings: [String], kept_sources: [Kept]
    }

    var isRunning: Bool { running != nil }

    /// 手动选的录音里，排在后面的还有几批。
    var queued: Int { batches.count - (running == .picked ? 1 : 0) }

    /// 收件夹里还剩下的录音；正在转写的不算。
    var leftovers: Int { (running == .inbox ? 0 : waiting) + kept }

    func pickFilesAndRun() {
        let panel = NSOpenPanel()
        panel.title = "选择要转成文字的录音"
        panel.allowsMultipleSelection = true
        panel.canChooseDirectories = false
        if panel.runModal() == .OK { handleDroppedURLs(panel.urls) }
    }

    func handleDroppedURLs(_ urls: [URL]) {
        let files = urls.filter(RecordingInbox.isAudio).map(\.path)
        guard !files.isEmpty else {
            noticeBanner = "请拖入 MP3、MP4、M4A、WAV 或 FLAC 录音。"
            return
        }
        batches.append(files)
        if worker == nil { lastError = Self.noWorker }
        else if !engine.modelReady { noticeBanner = "已收下 \(files.count) 个录音。语音模型下载好后，会自动开始转写。" }
        else if isRunning { noticeBanner = "已排队，当前这批做完接着做。" }
        startNext()
    }

    /// 接着转写收件夹里剩下的录音。
    func continueInbox() {
        held = false
        startNext()
    }

    func cancelBatchRun() {
        guard let workerPID else { return }
        cancelled = true
        kill(workerPID, SIGTERM)
    }

    func revealLeftovers() {
        NSWorkspace.shared.open(waiting > 0 ? inbox.folder : inbox.keptFolder)
    }

    private func startNext() {
        guard running == nil, engine.modelReady, let worker else { return }
        let ready = batches.map { $0.filter(FileManager.default.fileExists) }
        let gone = batches.joined().count - ready.joined().count
        if gone > 0 {
            batches = ready.filter { !$0.isEmpty }
            skipped = "排队的录音里有 \(gone) 个已经不在原处，跳过了。"
            noticeBanner = skipped
        }
        let source: Source = batches.isEmpty ? .inbox : .picked
        let files = source == .picked ? batches[0] : held ? [] : inbox.waiting.map(\.path)
        guard !files.isEmpty else { return }
        begin(source, detail: "共 \(files.count) 个录音")          // 必须在让出主线程之前占住，否则会同时起两个
        Task { await transcribe(files, from: source, with: worker) }
    }

    private func begin(_ source: Source, detail text: String) {
        (running, cancelled) = (source, false)
        (stage, progress, detail, lastError) = ("starting", 0, text, "")
    }

    private func transcribe(_ files: [String], from source: Source, with worker: OfflineWorker) async {
        var args = vaultArgs + ["run"] + files + ["--quiet"]
        if source == .inbox || deleteSourceAfterCommit { args.append("--delete-source") }
        if !useLiveAnchor { args.append("--no-anchor") }
        let watching = watchProgress()
        do {
            let out = try await worker.run(args) { pid in Task { @MainActor [weak self] in self?.workerPID = pid } }
            report(try JSONDecoder().decode(RunResult.self, from: out), from: source)
            if source == .picked { batches.removeFirst() }
            // 转写完的都删掉或挪走了。万一还有留在原处的，等用户来看，不要一遍遍重做
            else { held = files.contains(where: FileManager.default.fileExists) }
        } catch {
            guard !quitting else { return }         // 应用要退出了：队列原样留着，下次打开接着做
            if !(error is CancellationError) { lastError = error.localizedDescription }
            putAside(source)
        }
        watching.cancel()
        finish()
    }

    /// 中止了、或做不下去：手动选的移出队列，收件夹里的留着等用户说继续。
    private func putAside(_ source: Source) {
        switch source {
        case .picked:
            batches.removeFirst()
            if cancelled { noticeBanner = "已中止。再选一次同样的录音，会从断开的地方接着做。" }
        case .inbox:
            held = true
            if cancelled { noticeBanner = "已中止。录音还在，点「继续转写」会从断开的地方接着做。" }
        }
    }

    private func finish() {
        (running, workerPID) = (nil, nil)
        refreshInbox()
        reloadSessions()
        refreshContacts()
        startNext()
    }

    private func report(_ result: RunResult, from source: Source) {
        noticeBanner = result.detail + "。" + skipped
        skipped = ""
        if source == .inbox { result.kept_sources.forEach { inbox.keep(URL(fileURLWithPath: $0.source)) } }
        let problems = result.kept_sources.isEmpty ? result.warnings
            : result.kept_sources.map { "\(($0.source as NSString).lastPathComponent)：\($0.reason)" }
        if !problems.isEmpty { lastError = "有录音没能完整转成文字，原件都留着：\n" + problems.joined(separator: "\n") }
    }

    private func refreshInbox() {
        waiting = inbox.waiting.count
        kept = inbox.kept.count
    }

    // ---------------- 进度 ----------------
    private func readRunState() -> RunState? {
        guard let data = try? Data(contentsOf: root.appendingPathComponent("batch_state.json")) else { return nil }
        return try? JSONDecoder().decode(RunState.self, from: data)
    }

    private func watchProgress() -> Task<Void, Never> {
        Task {
            while !Task.isCancelled {
                if let s = readRunState(), s.pid == workerPID {     // 刚起步时文件里还是上一次的内容
                    (stage, progress, detail) = (s.stage, s.pct, s.detail)
                }
                try? await Task.sleep(for: .seconds(1))
            }
        }
    }

    /// 上次应用异常退出时留下、还在转写的离线进程。
    private func strayWorker() -> RunState? {
        guard let s = readRunState(), s.running, Date().timeIntervalSince1970 - s.heartbeat < 30, kill(s.pid, 0) == 0 else { return nil }
        return s
    }

    /// 等它做完再继续。它的结果没有人收，所以那批录音仍在队列里，重跑一遍很快：已转写的部分直接沿用。
    private func follow(_ stray: RunState) {
        func names(_ paths: [String]?) -> [String]? { paths?.map { ($0 as NSString).lastPathComponent } }
        let source: Source = names(batches.first) == names(stray.files) ? .picked : .inbox
        begin(source, detail: stray.detail)
        workerPID = stray.pid
        let watching = watchProgress()
        Task {
            while strayWorker()?.pid == stray.pid { try? await Task.sleep(for: .seconds(1)) }
            watching.cancel()
            if cancelled { putAside(source) }
            finish()
        }
    }

    // ========================================================================
    //  录音笔 / U 盘
    // ========================================================================
    private static func externalVolumes() -> [(name: String, url: URL)] {
        let keys: Set<URLResourceKey> = [.volumeNameKey, .volumeIsRemovableKey, .volumeIsEjectableKey, .volumeIsInternalKey]
        let urls = FileManager.default.mountedVolumeURLs(includingResourceValuesForKeys: Array(keys), options: .skipHiddenVolumes) ?? []
        return urls.compactMap { url in
            guard let v = try? url.resourceValues(forKeys: keys), let name = v.volumeName, !name.isEmpty,
                  v.volumeIsRemovable == true || v.volumeIsEjectable == true || v.volumeIsInternal == false else { return nil }
            return (name, url)
        }.sorted { $0.name < $1.name }
    }

    /// 按卷名找，不按路径：两个盘同名时，系统会把后插的那个挂在「名字 1」下。
    private var boundVolume: URL? {
        boundVolumeName.isEmpty ? nil : Self.externalVolumes().first { $0.name.caseInsensitiveCompare(boundVolumeName) == .orderedSame }?.url
    }

    func refreshMountedVolumes() { mountedVolumes = Self.externalVolumes().map(\.name) }

    private func watchVolumes() {
        refreshMountedVolumes()
        let center = NSWorkspace.shared.notificationCenter
        center.publisher(for: NSWorkspace.didMountNotification).receive(on: DispatchQueue.main).sink { [weak self] note in
            guard let self else { return }
            refreshMountedVolumes()
            let mounted = note.userInfo?[NSWorkspace.volumeURLUserInfoKey] as? URL
            if autoImportUSB, let bound = boundVolume, mounted?.path == bound.path { importRecordings(from: bound) }
        }.store(in: &following)
        center.publisher(for: NSWorkspace.didUnmountNotification).receive(on: DispatchQueue.main).sink { [weak self] _ in
            self?.refreshMountedVolumes()
        }.store(in: &following)
    }

    func scanBoundVolumeNow() {
        guard let volume = boundVolume else {
            noticeBanner = "没有看到「\(boundVolumeName)」，请插上后再试。"
            return
        }
        importRecordings(from: volume)
    }

    func importRecordings(from volume: URL) {
        guard !importing else { return }
        importing = true
        let name = boundVolumeName, inbox = inbox
        noticeBanner = "正在查看「\(name)」里有没有新录音…"
        Task {
            let haul = await Task.detached(priority: .userInitiated) {
                inbox.collect(from: volume) { done, total in
                    Task { @MainActor [weak self] in self?.noticeBanner = "正在拷贝第 \(done + 1) 个录音，共 \(total) 个。先别拔「\(name)」。" }
                }
            }.value
            importing = false
            if haul.copied > 0 {
                held = false
                noticeBanner = "已拷入 \(haul.copied) 个录音，可以拔下「\(name)」了。" + (engine.modelReady ? "接下来自动转写。" : "语音模型下载好后会自动转写。")
            } else {
                noticeBanner = haul.problem.isEmpty ? "「\(name)」里没有新录音。" : ""
            }
            refreshInbox()
            startNext()
            if !haul.problem.isEmpty { lastError = "有录音没能从「\(name)」拷进来，下次插上会再试。\(haul.problem)" }
        }
    }

    // ========================================================================
    //  已处理批次：试听、改名、隐藏
    // ========================================================================
    var currentSession: BatchSessionSummary? {
        sessions.first { $0.dateKey == selectedDateKey } ?? sessions.first
    }

    private var vaultArgs: [String] { vault.isEmpty ? [] : ["--vault", vault] }

    func reloadSessions() {
        guard !vault.isEmpty else { return }
        let folder = URL(fileURLWithPath: vault)
        Task {
            let fresh = await sessionReader.load(vault: folder)
            guard folder.path == vault, fresh != sessions else { return }       // 读的时候换了保存位置，这份就作废
            sessions = fresh
        }
    }

    /// 跑一条很快就完的子命令。
    private func ask(_ args: [String]) async throws -> Data {
        guard let worker else { throw OfflineWorker.Failure(reason: Self.noWorker) }
        return try await worker.run(args)
    }

    private static let noWorker = "没有找到离线引擎，请重新安装言壤。"

    private func edit(_ args: [String], done notice: String) {
        guard !editing else { return }
        editing = true
        Task {
            do {
                _ = try await ask(vaultArgs + args)
                noticeBanner = notice
            } catch {
                lastError = error.localizedDescription
            }
            editing = false
            reloadSessions()
            refreshContacts()
        }
    }

    func renameSpeaker(dateKey: String, fromID: String, toName: String) {
        edit(["rename", "--date", dateKey, "--from", fromID, "--to", toName],
             done: "已备注为「\(toName)」并记住 TA 的声音，\(dateKey) 的笔记已更新。")
    }

    func claimSpeaker(dateKey: String, fromID: String) {
        edit(["rename", "--date", dateKey, "--from", fromID, "--to", Enrollment.selfName, "--as-self"],
             done: "已归为「我」，\(dateKey) 的笔记已更新。")
    }

    func toggleHideSpeaker(dateKey: String, speakerID: String, currentlyHidden: Bool) {
        edit(["hide", "--date", dateKey, "--speaker", speakerID] + (currentlyHidden ? ["--unhide"] : []),
             done: currentlyHidden ? "已恢复显示。" : "已从 \(dateKey) 的笔记里收起。")
    }

    func openDayNote(_ dateKey: String) {
        NSWorkspace.shared.open(URL(fileURLWithPath: vault).appendingPathComponent("\(dateKey).md"))
    }

    func togglePlayClip(_ path: String) {
        player?.stop()
        guard playingClipPath != path else { return playingClipPath = nil }
        do {
            let p = try AVAudioPlayer(contentsOf: URL(fileURLWithPath: path))
            p.delegate = self
            p.play()
            (player, playingClipPath) = (p, path)
        } catch {
            playingClipPath = nil
            noticeBanner = "这段播放不了：\(error.localizedDescription)"
        }
    }

    nonisolated func audioPlayerDidFinishPlaying(_ ended: AVAudioPlayer, successfully flag: Bool) {
        let id = ObjectIdentifier(ended)
        Task { @MainActor [weak self] in
            if let self, let player, ObjectIdentifier(player) == id { playingClipPath = nil }     // 可能已经在放下一段了
        }
    }

    // ========================================================================
    //  声纹名录
    // ========================================================================
    func refreshContacts() {
        Task {
            if let out = try? await ask(["speakers"]), let list = try? JSONDecoder().decode([EnrolledSpeaker].self, from: out),
               list != contacts { contacts = list }
        }
    }

    func renameContact(id: String, to name: String) {
        let clean = name.trimmingCharacters(in: .whitespacesAndNewlines)
        if !clean.isEmpty { edit(["rename-contact", "--id", id, "--to", clean], done: "已改名为「\(clean)」。") }
    }

    func deleteContact(id: String, name: String) {
        edit(["delete-speaker", "--id", id], done: "已删除「\(name)」的声纹。")
    }

    /// 下载离线分声与声纹组件，声纹名录和离线转写都要用。
    func downloadDiarizeModels() { Task { await prepareVoiceModels() } }

    private func prepareVoiceModels() async -> Bool {
        if engine.diarizeReady { return true }
        guard !preparing else { return false }
        preparing = true
        defer { preparing = false }
        noticeBanner = "正在下载分声与声纹组件（约 30 MB）…"
        do {
            _ = try await ask(["ensure-models"])
            noticeBanner = "分声与声纹组件已就绪。"
            return true
        } catch {
            noticeBanner = ""
            lastError = "分声与声纹组件没有下载完：\(error.localizedDescription)"
            return false
        }
    }

    func enrollSelfFromAudioPicker() {
        let panel = NSOpenPanel()
        panel.title = "选择一段 15–30 秒、只有你自己说话的清晰录音"
        panel.allowsMultipleSelection = false
        guard panel.runModal() == .OK, let url = panel.url else { return }
        Task {
            guard await prepareVoiceModels() else { return }
            noticeBanner = "正在分析你的声音…"
            do {
                _ = try await ask(["enroll-self", url.path])
                noticeBanner = "已记住你的声音，以后导入的录音会自动认出你。"
            } catch {
                noticeBanner = ""
                lastError = error.localizedDescription
            }
            refreshContacts()
        }
    }

    // ---------------- 用麦克风朗读登记 ----------------
    private struct EnrollResult: Decodable { let live_error: String? }

    func startMicEnroll(name: String = Enrollment.selfName, seconds: Double = 20) {
        guard enrollment == nil else { return }
        (lastError, noticeBanner, micPermissionDenied) = ("", "", false)
        Task {
            guard await prepareVoiceModels() else { return }        // 先备好组件，免得读完才说存不了
            guard await AVCaptureDevice.requestAccess(for: .audio) else {
                micPermissionDenied = true
                lastError = "没有麦克风权限，请在系统设置里允许言壤使用麦克风。"
                return
            }
            await pauseLive()
            beginReading(name: name, seconds: seconds)
        }
    }

    /// 照着稿子念的话不是日志：先让实时引擎停下，念完再恢复。
    private func pauseLive() async {
        guard !engine.muted else { return }
        noticeBanner = "正在打开麦克风…"
        pausedForReading = true
        engine.setMuted(true)
        for _ in 0..<30 where engine.isSaving("muted") { try? await Task.sleep(for: .milliseconds(100)) }
    }

    private func beginReading(name: String, seconds: Double) {
        guard enrollment == nil else { return }                     // 连点了两下
        let recorder = NativeMicRecorder(
            targetSeconds: seconds,
            onProgress: { [weak self] voiced, level in
                self?.enrollment?.voicedSec = voiced
                self?.enrollment?.level = level
            },
            onFinish: { [weak self] result in self?.endReading(name: name, result) })
        do {
            try recorder.start()
        } catch {
            lastError = "麦克风打不开：\(error.localizedDescription)"
            return resumeLive()
        }
        micRecorder = recorder
        noticeBanner = ""
        enrollment = Enrollment(name: name, targetSec: seconds)
    }

    private func resumeLive() {
        micRecorder = nil
        if pausedForReading { engine.setMuted(false) }
        pausedForReading = false
    }

    private func endReading(name: String, _ result: Result<URL, Error>) {
        resumeLive()
        guard case .success(let recording) = result else {
            enrollment = nil
            if case .failure(let error) = result { lastError = error.localizedDescription }
            return
        }
        enrollment?.saving = true
        let isSelf = name == Enrollment.selfName
        Task {
            do {
                let out = try await ask(["enroll-self", recording.path, "--name", name] + (isSelf ? ["--sync-live"] : []))
                let liveError = try JSONDecoder().decode(EnrollResult.self, from: out).live_error ?? ""
                if !isSelf {
                    noticeBanner = "已记住「\(name)」的声音，以后导入的录音会自动标出姓名。"
                } else if liveError.isEmpty {
                    noticeBanner = "已记住你的声音，实时记录和导入的录音都能认出你。"
                } else {
                    noticeBanner = "已记住你的声音，导入的录音能认出你。"
                    lastError = "实时记录用的声纹没有更新，它的组件要联网下载。请联网后再录一次。"
                }
            } catch {
                lastError = error.localizedDescription
            }
            try? FileManager.default.removeItem(at: recording)
            enrollment = nil
            refreshContacts()
        }
    }

    func cancelMicEnroll() {
        micRecorder?.cancel()
        resumeLive()
        enrollment = nil
    }
}
