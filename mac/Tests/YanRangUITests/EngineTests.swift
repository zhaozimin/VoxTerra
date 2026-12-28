import XCTest
@testable import YanRangUI

/*
 * [INPUT]: 依赖 Support 的假引擎状态；被测 Engine
 * [OUTPUT]: 可执行测试——「到底在不在听」的判定、刚改的设置不被旧状态闪回、笔记变化的感知
 * [POS]: 界面状态中枢的行为锚点
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
@MainActor
final class EngineTests: TempDirCase {
    private func beat(_ engine: Engine, _ times: Int = 1) { for _ in 0..<times { engine.reload() } }

    func testNeverSaysListeningWhenNothingCanBeRecorded() throws {
        try publish()
        let engine = Engine(root: dir, ticking: false)
        XCTAssertEqual(engine.statusText, "聆听中")
        XCTAssertTrue(engine.working)

        for (code, words) in [("mic_denied", "没有麦克风权限"), ("mic_lost", "麦克风断开"), ("model_missing", "缺语音模型"),
                              ("not_saved", "笔记写不进去"), ("mic_silent", "听不到声音")] {
            try publish(["issue": ["code": code, "detail": ""]])
            beat(engine)
            XCTAssertEqual(engine.statusText, words)
            XCTAssertFalse(engine.working, code)
        }
        try publish(["model": ["ready": false, "dl_id": "turbo"] as [String: Any]])
        beat(engine)
        XCTAssertEqual(engine.statusText, "正在下载模型")
        XCTAssertFalse(engine.working)

        try publish(["live": false])
        beat(engine)
        XCTAssertEqual(engine.statusText, "准备中")
    }

    func testSmallProblemsAreShownButListeningGoesOn() throws {
        try publish(["issue": ["code": "gate_down", "detail": "ImportError"]])
        let engine = Engine(root: dir, ticking: false)
        XCTAssertEqual(engine.statusText, "聆听中")
        XCTAssertEqual(engine.issue?.detail, "ImportError")

        engine.dismissIssue()
        beat(engine)
        XCTAssertNil(engine.issue, "用户说知道了，就不再重复")
        try publish(["issue": ["code": "mic_substitute", "detail": "USB 麦克风"]])
        beat(engine)
        XCTAssertNotNil(engine.issue, "换了一个问题要再提示")
        try publish()
        beat(engine)
        try publish(["issue": ["code": "gate_down", "detail": "ImportError"]])
        beat(engine)
        XCTAssertNotNil(engine.issue, "好了之后又坏，要再提示")
    }

    func testDeadEngineIsNoticedAfterAShortWait() throws {
        try publish()
        let engine = Engine(root: dir, ticking: false)
        try publish(["heartbeat": Date().timeIntervalSince1970 - 60])
        beat(engine, 4)
        XCTAssertEqual(engine.phase, .listening, "电脑刚睡醒时状态都是旧的，先等几拍")
        beat(engine)
        XCTAssertEqual([engine.statusText, engine.issue?.text], ["没有运行", Issue.engineDown.text])
        try publish()
        beat(engine)
        XCTAssertEqual(engine.phase, .listening)
        XCTAssertNil(engine.issue)
    }

    func testYesterdaysStateIsNotShownAsToday() throws {
        try write("- **09:00** 昨天说的\n", to: "vault/2020-01-01.md")
        try publish(["heartbeat": 0, "today_key": "2020-01-01", "count": 57, "issue": ["code": "mic_lost", "detail": ""]])
        let engine = Engine(root: dir, ticking: false)
        XCTAssertEqual(engine.phase, .starting)
        XCTAssertNil(engine.issue, "上次退出前的问题不算现在的")
        XCTAssertEqual(engine.todayKey, Day.today(in: "Asia/Shanghai"))
        XCTAssertEqual([engine.count, engine.dropped], [0, 0])
        XCTAssertEqual(engine.cfgTimezone, "Asia/Shanghai", "设置照样回显")
    }

    func testNewSettingStaysUntilTheEngineHasDoneIt() throws {
        try publish(["done": ""])
        let engine = Engine(root: dir, ticking: false)
        engine.setTimezone("Asia/Tokyo")
        beat(engine)
        XCTAssertEqual(engine.cfgTimezone, "Asia/Tokyo", "旧状态不能把刚选的闪回去")
        XCTAssertTrue(engine.isSaving("timezone"))
        XCTAssertFalse(engine.isSaving("params"))

        let id = try XCTUnwrap(FileManager.default.contentsOfDirectory(atPath: dir.appendingPathComponent("commands").path).first)
        try publish(["done": String(id.dropLast(5)), "settings": ["timezone": ""]])
        beat(engine)
        XCTAssertFalse(engine.isSaving("timezone"))
        XCTAssertEqual(engine.cfgTimezone, "", "执行过了，以引擎的说法为准")
    }

    func testCommandThatCannotBeSentDoesNotPretendToBeSaved() throws {
        try publish()
        try write("占住了文件夹的位置", to: "commands")
        let engine = Engine(root: dir, ticking: false)
        engine.setSpeakerGate(false)
        XCTAssertFalse(engine.isSaving("speaker_gate"))
        beat(engine)
        XCTAssertTrue(engine.speakerOn)
    }

    func testModelButtons() throws {
        try publish(["model": ["dl_id": NSNull()] as [String: Any]])
        let engine = Engine(root: dir, ticking: false)
        XCTAssertTrue(engine.isUsing(engine.models[0]))
        engine.deleteModel("turbo")
        XCTAssertEqual(engine.models[0].state, .downloaded, "正在用的不能删")
        engine.downloadModel("small")
        engine.downloadModel("base")
        XCTAssertTrue(engine.isDownloading)
        XCTAssertEqual(try commands().map { ($0["args"] as? [String: String])?["id"] }, ["small"], "一次只下一个")
    }

    func testNotesAreReadAgainOnlyWhenTheyChange() async throws {
        try write("# 标题\n\n- **09:00** 第一句\n", to: "vault/2026-12-28.md")
        try write("- **08:00** 旧的\n", to: "vault/2026-12-01.md")
        let today: [String: Any] = ["today_key": "2026-12-28", "today_file": dir.appendingPathComponent("vault/2026-12-28.md").path]
        try publish(today)
        let engine = Engine(root: dir, ticking: false)
        await eventually("读出今天的笔记") { engine.today.map(\.text) == ["第一句"] }
        XCTAssertEqual(engine.days, ["2026-12-01", "2026-12-28"])
        let seen = engine.notesVersion
        beat(engine, 3)
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertEqual(engine.notesVersion, seen, "没有变化就不重读")

        try write("- **09:00** 第一句\n- **09:05:10** [我] 离线合并进来的\n", to: "vault/2026-12-28.md")
        beat(engine)
        await eventually("看到合并后的内容") { engine.today.map(\.text) == ["第一句", "[我] 离线合并进来的"] }
        let note = try FileHandle(forWritingTo: dir.appendingPathComponent("vault/2026-12-28.md"))      // 就地改写，文件夹的修改时刻不变
        try note.seekToEnd()
        try note.write(contentsOf: Data("- **09:06** 自己在别处补的\n".utf8))
        try note.close()
        beat(engine)
        await eventually("看到别处的改动") { engine.today.last?.text == "自己在别处补的" }
        let old = await engine.lines(on: "2026-12-01")
        XCTAssertEqual(old.map(\.text), ["旧的"])
    }

    func testBacklogIsMentionedOnlyWhenItMatters() throws {
        let engine = Engine(root: dir, ticking: false)
        for (sec, shown) in [(3.0, 0), (19.9, 0), (24.0, 20), (31.5, 30)] {
            try publish(["backlog_sec": sec])
            beat(engine)
            XCTAssertEqual(engine.lagSec, shown)
        }
    }

    func testUpdateStates() throws {
        for (update, expected) in [
            (["checking": false, "checked": false, "failed": false, "latest": NSNull(), "mode": "none", "patch_available": ""] as [String: Any], UpdateState.unchecked),
            (["checking": true, "checked": false, "failed": false, "latest": NSNull(), "mode": "none", "patch_available": ""], .checking),
            (["checking": false, "checked": true, "failed": false, "latest": NSNull(), "mode": "none", "patch_available": ""], .upToDate),
            (["checking": false, "checked": true, "failed": true, "latest": NSNull(), "mode": "none", "patch_available": ""], .failed),
            (["checking": false, "checked": true, "failed": false, "latest": NSNull(), "mode": "hot_patch", "patch_available": "2.2-p1"], .hotPatch("2.2-p1")),
            (["checking": false, "checked": true, "failed": false, "latest": "3.0", "mode": "force", "patch_available": ""], .forced("3.0")),
        ] {
            try publish(["update": update])
            XCTAssertEqual(Engine(root: dir, ticking: false).update, expected)
        }

        // 强更时状态丸绝不能报「聆听中」；整包校验通过准备重启时仅触发一次退出回调
        try publish(["update": ["mode": "force", "latest": "3.0", "stage": "ready_to_relaunch"] as [String: Any]])
        var relaunches = 0
        let engine = Engine(root: dir, ticking: false)
        engine.onReadyToRelaunch = { relaunches += 1 }
        engine.reload()
        engine.reload()
        XCTAssertTrue(engine.updateInfo.isForced)
        XCTAssertEqual(engine.statusText, "需要更新")
        XCTAssertFalse(engine.working)
        XCTAssertEqual(relaunches, 1)
    }

    func testNoStateAtAllIsCalm() {
        let engine = Engine(root: dir, ticking: false)
        XCTAssertEqual([engine.statusText, engine.vault], ["准备中", ""])
        XCTAssertFalse(engine.loaded)
        beat(engine, 60)
        XCTAssertEqual(engine.phase, .down, "一分钟还没起来，就要说出来")
    }
}
