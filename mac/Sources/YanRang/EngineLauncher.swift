import Foundation

/*
 * [INPUT]: 依赖 Foundation 的 Process；依赖 Bridge.swift 的 dataFolder；拉起同包内的 Contents/MacOS/VoiceLog，
 *          开发时改用环境变量 VOICELOG_PYTHON + VOICELOG_ENGINE 指定的源码引擎
 * [OUTPUT]: 对外提供 EngineLauncher(start/stop)
 * [POS]: 看管录音引擎这个子进程，由 AppDelegate 持有：应用起它就起，意外退出再拉起，应用退出它收尾退出。
 *        同一份数据只有一台引擎在记录，由引擎自己的锁保证(见 voicelog_menubar.py)
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
@MainActor
final class EngineLauncher {
    private static let alreadyRunning: Int32 = 3        // 引擎的退出码：另一台引擎正在记录
    private static let hotReload: Int32 = 42            // 引擎的退出码：热补丁落盘完成，请立刻拉起新引擎

    private let root: URL
    private let command: (exe: String, args: [String])?
    private let pace: Double                            // 重试间隔的倍率，测试时调快
    private var process: Process?
    private var startedAt = Date()
    private var wanted = false
    private var hasRun = false
    private var failures = 0                            // 连续几次没跑满一分钟就退出

    init(root: URL = dataFolder, command: (exe: String, args: [String])? = EngineLauncher.locate(), pace: Double = 1) {
        (self.root, self.command, self.pace) = (root, command, pace)
    }

    nonisolated static func locate() -> (exe: String, args: [String])? {
        let bundled = Bundle.main.bundleURL.appendingPathComponent("Contents/MacOS/VoiceLog").path
        if FileManager.default.isExecutableFile(atPath: bundled) { return (bundled, []) }
        let env = ProcessInfo.processInfo.environment
        if let python = env["VOICELOG_PYTHON"], let script = env["VOICELOG_ENGINE"] { return (python, [script]) }
        return nil
    }

    func start() {
        wanted = true
        launch()
    }

    /// 请引擎收尾退出：它先关麦克风，再把听到的写完。应用不必等，引擎自己会走完。
    func stop() {
        wanted = false
        process?.terminate()
    }

    private func launch() {
        guard wanted, process == nil else { return }
        guard let command else { return NSLog("没有找到录音引擎：应用包里没有内嵌，也没有设置 VOICELOG_PYTHON 与 VOICELOG_ENGINE") }
        let last = lastState()
        // 2.0 的引擎不认锁，应用崩溃后会留在后台继续记录。等它停下再接手，否则每句话都写两遍
        if last["schema"] as? Int == 1, Date().timeIntervalSince1970 - (last["heartbeat"] as? Double ?? 0) < 6 { return retry(after: 5) }

        let p = Process()
        p.executableURL = URL(fileURLWithPath: command.exe)
        p.arguments = command.args
        var env = ProcessInfo.processInfo.environment
        env["VOICELOG_HEADLESS"] = "1"
        env["VOICELOG_PARENT_PID"] = String(getpid())           // 应用不在了，引擎随之退出
        if Bundle.main.bundleURL.pathExtension == "app" {
            env["VOICELOG_APP_BUNDLE"] = Bundle.main.bundleURL.path
        }
        if hasRun, last["muted"] as? Bool == true { env["VOICELOG_START_MUTED"] = "1" }     // 暂停中意外重启，仍然暂停
        p.environment = env
        p.terminationHandler = { [weak self] p in
            let code = p.terminationStatus
            Task { @MainActor in self?.ended(code) }
        }
        do {
            try p.run()
            (process, startedAt, hasRun) = (p, Date(), true)
        } catch {
            NSLog("录音引擎没能启动: %@", error.localizedDescription)
            retry(after: 30)
        }
    }

    private func ended(_ code: Int32) {
        process = nil
        guard wanted else { return }
        if code == Self.hotReload {
            failures = 0
            return retry(after: 0.2)
        }
        NSLog("录音引擎退出了，代码 %d", code)
        failures = Date().timeIntervalSince(startedAt) > 60 ? 1 : failures + 1
        retry(after: code == Self.alreadyRunning ? 30 : min(60, pow(2, Double(failures))))
    }

    private func retry(after sec: Double) {
        DispatchQueue.main.asyncAfter(deadline: .now() + sec * pace) { [weak self] in
            MainActor.assumeIsolated { self?.launch() }
        }
    }

    private func lastState() -> [String: Any] {
        guard let data = try? Data(contentsOf: root.appendingPathComponent("state.json")),
              let state = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return [:] }
        return state
    }
}
