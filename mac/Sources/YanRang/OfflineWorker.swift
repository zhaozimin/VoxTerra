import Foundation

/*
 * [INPUT]: 依赖 Foundation 的 Process；调用同包内的 Contents/MacOS/VoiceLog --batch-worker，开发时改用源码 voicelog/batch_worker.py
 * [OUTPUT]: 对外提供 OfflineWorker(find/run) 与它的 Failure
 * [POS]: 界面调用离线进程的唯一方式：一条子命令起一个进程，做完即退出。成功返回标准输出，失败给出能直接显示的原因
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
struct OfflineWorker: Sendable {
    let executable: String
    var leading: [String] = []          // 子命令之前的固定参数

    struct Failure: LocalizedError {
        let reason: String
        var errorDescription: String? { reason }
    }

    static func find() -> OfflineWorker? {
        let fm = FileManager.default, app = Bundle.main.bundleURL
        let bundled = app.appendingPathComponent("Contents/MacOS/VoiceLog").path
        if fm.isExecutableFile(atPath: bundled) { return OfflineWorker(executable: bundled, leading: ["--batch-worker"]) }
        // 开发时：应用包在 <仓库>/mac 里，离线进程的源码在 <仓库>/voicelog 里
        let env = ProcessInfo.processInfo.environment
        let script = env["VOICELOG_BATCH_WORKER"]
            ?? app.deletingLastPathComponent().deletingLastPathComponent().appendingPathComponent("voicelog/batch_worker.py").path
        let python = env["VOICELOG_PYTHON"] ?? fm.homeDirectoryForCurrentUser.appendingPathComponent("voicelog-venv/bin/python").path
        return fm.fileExists(atPath: script) && fm.isExecutableFile(atPath: python)
            ? OfflineWorker(executable: python, leading: [script]) : nil
    }

    /// 跑完一条子命令。started 交出进程号，向它发 SIGTERM 即可中止，这时抛出 CancellationError。
    @discardableResult
    func run(_ args: [String], started: @escaping @Sendable (pid_t) -> Void = { _ in }) async throws -> Data {
        let process = Process(), output = Pipe(), errors = Pipe()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = leading + args
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = output
        process.standardError = errors

        // 两路输出必须边跑边读：管道只有 64 KB，写满后对方会一直等，这边又在等它结束
        async let out = Self.drain(output)
        async let err = Self.drain(errors)
        do {
            try await withCheckedThrowingContinuation { (ended: CheckedContinuation<Void, Error>) in
                process.terminationHandler = { _ in ended.resume() }
                do {
                    try process.run()
                    started(process.processIdentifier)
                } catch {
                    process.terminationHandler = nil
                    try? output.fileHandleForWriting.close()        // 进程没起来，没有人会关这两头
                    try? errors.fileHandleForWriting.close()
                    ended.resume(throwing: Failure(reason: "离线进程没能启动：\(error.localizedDescription)"))
                }
            }
        }
        let (result, said) = await (out, err)
        if process.terminationReason == .uncaughtSignal, process.terminationStatus == SIGTERM { throw CancellationError() }
        guard process.terminationStatus == 0 else {
            throw Failure(reason: Self.reason(in: said) ?? "离线进程意外退出（代码 \(process.terminationStatus)）")
        }
        return result
    }

    private static func drain(_ pipe: Pipe) async -> Data {
        await withCheckedContinuation { done in
            DispatchQueue.global(qos: .utility).async { done.resume(returning: pipe.fileHandleForReading.readDataToEndOfFile()) }
        }
    }

    /// 离线进程失败时，标准错误的最后一行是「[错误] 」开头、写给用户看的原因。
    private static func reason(in errors: Data) -> String? {
        String(decoding: errors, as: UTF8.self).split(whereSeparator: \.isNewline)
            .last { $0.hasPrefix("[错误] ") }.map { String($0.dropFirst(5)) }
    }
}
