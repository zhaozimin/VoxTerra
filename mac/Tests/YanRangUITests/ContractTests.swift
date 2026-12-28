import XCTest
@testable import YanRangUI

/*
 * [INPUT]: 依赖 Support 的样例读取；被测 Bridge、Engine、Issue、PARAMS、SessionReader
 * [OUTPUT]: 可执行测试——界面这一侧与 tests/contract 的样例对得上；Python 那一侧由 tests/test_engine.py 等对照同一批样例
 * [POS]: 两种语言之间约定的守门人：任何一边改了字段、命令、代号或默认值，两边必有一边不通过
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
@MainActor
final class ContractTests: TempDirCase {
    func testEveryPublishedFieldReachesTheInterface() throws {
        var state = try contractObject("state.json")
        state["heartbeat"] = Date().timeIntervalSince1970
        try write(json: state, to: "state.json")
        let engine = Engine(root: dir, ticking: false)

        XCTAssertEqual(engine.phase, .listening)
        XCTAssertEqual(engine.issue, Issue(code: "on_fallback", detail: "/Volumes/日志盘/日志"))
        XCTAssertEqual([engine.count, engine.dropped, engine.lagSec], [57, 12, 0])
        XCTAssertEqual([engine.modelID, engine.modelName, engine.modelLabel], ["turbo", "whisper-mlx-turbo", "标准推荐（Whisper Turbo）"])
        XCTAssertEqual(engine.models.map(\.state), [.downloaded, .notDownloaded, .downloading(0.42), .notDownloaded, .downloaded])
        XCTAssertEqual(engine.modelNote, "「Whisper Base」没有下载完，进度已保留。再点「下载」会接着下。")
        XCTAssertTrue(engine.modelReady && engine.diarizeReady && engine.enrolled && engine.speakerOn && engine.loaded)
        XCTAssertEqual(engine.update, .available("2.3"))
        XCTAssertEqual(engine.updateInfo.mode, "optional")
        XCTAssertEqual([engine.vault, engine.todayKey], ["/Volumes/日志盘/日志", "2026-12-28"])
        XCTAssertEqual([engine.cfgPrimaryLang, engine.cfgSecondaryLang, engine.cfgTimezone], ["zh", "en", "Asia/Shanghai"])
        XCTAssertEqual(engine.cfgKeywords, "克劳德 = Claude\nObsidian")
        XCTAssertEqual(engine.cfgParams, [
            "vad_threshold": 0.65, "min_speech_ms": 300, "min_silence_ms": 700, "min_rms_dbfs": -45,
            "speaker_threshold": 0.35, "speaker_min_verify_sec": 1.2, "max_utterance_sec": 30,
        ])
    }

    func testEveryActionSendsTheAgreedCommand() throws {
        try publish(["model": ["dl_id": NSNull(), "downloaded": ["turbo", "tiny"]] as [String: Any]])
        let engine = Engine(root: dir, ticking: false)
        engine.setMuted(true)
        engine.setMuted(false)
        engine.setSpeakerGate(false)
        engine.setVault("/Volumes/日志盘/日志")
        engine.setTimezone("Asia/Tokyo")
        engine.setPrimaryLang("ja")
        engine.setSecondaryLang("")
        engine.saveKeywords("克劳德 = Claude\nObsidian")
        engine.saveParams(["vad_threshold": 0.65, "min_speech_ms": 250])
        engine.downloadModel("small")
        engine.cancelDownload()
        engine.useModel("tiny")
        engine.deleteModel("turbo")
        engine.openConfig()
        engine.checkUpdate()
        engine.applyHotPatch()
        engine.applyAppUpdate()
        engine.cancelUpdate()

        let sent = try commands().map { ["cmd": $0["cmd"]!, "args": $0["args"]!] as NSDictionary }
        let agreed = try XCTUnwrap(contract("commands.json") as? [NSDictionary])
        XCTAssertEqual(sent, agreed)
    }

    func testEveryIssueTheEngineCanRaiseHasWords() throws {
        let source = try String(contentsOf: repo.appendingPathComponent("voicelog/engine.py"), encoding: .utf8)
        let codes = source.matches(of: #/return "([a-z_]+)", /#).map { String($0.1) }
        XCTAssertGreaterThanOrEqual(codes.count, 11)
        for code in codes { XCTAssertNotNil(Issue(code: code, detail: "细节"), "界面不认识 \(code)") }
        XCTAssertNil(Issue(code: "", detail: ""))
    }

    func testSliderDefaultsMatchTheEngine() throws {
        let agreed = try XCTUnwrap(contract("params.json") as? [String: Double])
        XCTAssertEqual(Dictionary(uniqueKeysWithValues: PARAMS.map { ($0.key, $0.def) }), agreed)
        for p in PARAMS { XCTAssertTrue((p.min...p.max).contains(p.def), p.key) }
    }

    func testSessionFileIsRead() async throws {
        try write(json: try contract("session.json"), to: "vault/.meta/2026-12-25.session.json")
        try write("", to: "vault/.meta/clips/20261225-230000/cluster_A_1.wav")
        let reader = SessionReader(), vault = try XCTUnwrap(dir).appendingPathComponent("vault")
        let sessions = await reader.load(vault: vault)

        let day = try XCTUnwrap(sessions.first)
        XCTAssertEqual([day.dateKey, day.anchorReason], ["2026-12-25", "与 18 句实时记录对上"])
        XCTAssertEqual([day.rawDurationSec, day.speechDurationSec], [3600.5, 1250.25])
        XCTAssertTrue(day.anchorLocked)
        XCTAssertEqual([day.overlapMerged, day.liveOnlyKept, day.offlineOtherAdded, day.totalRendered], [3, 40, 9, 61])
        XCTAssertEqual(day.speakers.map(\.id), ["me", "cluster:A", "contact:ab12"])
        XCTAssertEqual(day.speakers.map(\.turnCount), [12, 30, 5])
        // 笔记文件夹搬过家，切片仍按 .meta/clips 里的位置找到
        XCTAssertEqual(day.speakers[1].clips.map(\.clipPath), [vault.appendingPathComponent(".meta/clips/20261225-230000/cluster_A_1.wav").path])

        var changed = try contractObject("session.json")
        changed["merge_stats"] = ["overlap_merged": 3, "live_only_kept": 40, "offline_other_added": 9, "total_rendered": 99]
        try write(json: changed, to: "vault/.meta/2026-12-25.session.json")
        let again = await reader.load(vault: vault)
        XCTAssertEqual(again.first?.totalRendered, 99, "改名、重跑之后要读到新内容")
    }
}
