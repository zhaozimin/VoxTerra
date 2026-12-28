import Foundation

/*
 * [INPUT]: 依赖 Foundation；读引擎写的 state.json，往 commands/ 里放命令文件
 * [OUTPUT]: 对外提供 dataFolder(本机数据目录)、EngineState(引擎状态)、Bridge(收状态、发命令)
 * [POS]: 界面与实时引擎之间的两条单向通道，对面是 voicelog/bridge.py；字段与命令以 tests/contract 的样例为准，两边各有测试对照
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

/// 言壤的本机数据目录，与 Python 侧 storage.data_dir 相同。VOICELOG_DATA_DIR 可整体改道，开发与测试用。
let dataFolder: URL = {
    if let path = ProcessInfo.processInfo.environment["VOICELOG_DATA_DIR"], !path.isEmpty {
        return URL(fileURLWithPath: (path as NSString).expandingTildeInPath)
    }
    return FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/VoiceLog")
}()

/// 引擎每两秒写一次的状态。
struct EngineState: Decodable {
    struct Issue: Decodable { let code: String, detail: String }
    struct Model: Decodable {
        let ready: Bool, id: String, name: String       // id 为空：配置里写了五档之外的模型
        let downloaded: [String], diarize_ready: Bool
        let dl_id: String?, pct: Int                    // 正在下载哪一档、百分之几
        let result: String?, result_id: String?         // 上次下载的结果 ok / fail / cancelled，和它是哪一档
    }
    struct Speaker: Decodable { let enrolled: Bool, gate_on: Bool }
    struct Update: Decodable {
        let checking: Bool, checked: Bool, failed: Bool, latest: String?
        let mode: String, patch_id: String, patch_available: String
        let patch_notes: String, app_notes: String
        let force_title: String, force_message: String
        let stage: String, pct: Int, error: String
        let can_self_update: Bool, self_update_note: String, release_url: String
    }
    struct Settings: Decodable {
        let primary_language: String, secondary_language: String
        let timezone: String, keywords: String
        let vad_threshold: Double, min_speech_ms: Double, min_silence_ms: Double, min_rms_dbfs: Double
        let speaker_threshold: Double, speaker_min_verify_sec: Double, max_utterance_sec: Double

        var params: [String: Double] {
            ["vad_threshold": vad_threshold, "min_speech_ms": min_speech_ms, "min_silence_ms": min_silence_ms,
             "min_rms_dbfs": min_rms_dbfs, "speaker_threshold": speaker_threshold,
             "speaker_min_verify_sec": speaker_min_verify_sec, "max_utterance_sec": max_utterance_sec]
        }
    }

    let done: String            // 执行到哪条命令了：不大于它的都执行过
    let heartbeat: Double       // 写出这份状态的时刻；引擎正常退出时为 0
    let muted: Bool, live: Bool
    let backlog_sec: Double     // 说完了还没来得及识别的声音有多长
    let count: Int, dropped: Int
    let issue: Issue
    let today_key: String, today_file: String
    let model: Model
    let speaker: Speaker
    let update: Update
    let vault: String
    let settings: Settings
}

/// 引擎读不到界面、界面也读不到引擎，两边只通过数据目录里的文件往来。
final class Bridge {
    private let stateFile: URL, commands: URL
    private var sent = 0

    init(root: URL) {
        stateFile = root.appendingPathComponent("state.json")
        commands = root.appendingPathComponent("commands")
    }

    func read() -> EngineState? {
        guard let data = try? Data(contentsOf: stateFile) else { return nil }
        return try? JSONDecoder().decode(EngineState.self, from: data)
    }

    /// 发一条命令，返回它的编号；写不进去时返回 nil。每条命令一个文件，引擎按文件名顺序取走，谁也不会覆盖谁。
    @discardableResult
    func send(_ cmd: String, _ args: [String: Any] = [:]) -> String? {
        sent += 1
        let now = Date().timeIntervalSince1970
        let id = String(format: "%013.0f-%06d", now * 1000, sent)
        do {
            try FileManager.default.createDirectory(at: commands, withIntermediateDirectories: true)
            let data = try JSONSerialization.data(withJSONObject: ["cmd": cmd, "args": args, "ts": now] as [String: Any])
            try data.write(to: commands.appendingPathComponent(id + ".json"), options: .atomic)
            return id
        } catch {
            NSLog("命令 %@ 没能发出: %@", cmd, error.localizedDescription)
            return nil
        }
    }
}
