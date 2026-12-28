import XCTest
@testable import YanRangUI

/*
 * [INPUT]: 依赖 Support 的假子进程；被测 OfflineWorker、EngineLauncher
 * [OUTPUT]: 可执行测试——离线进程的输出、错误、中止；录音引擎的重启、退避、接手与退出
 * [POS]: 界面与两个 Python 子进程之间的行为锚点；子进程都是几行脚本，不启动真引擎
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
final class OfflineWorkerTests: TempDirCase {
    private func failure(_ body: String) async throws -> String {
        do {
            try await OfflineWorker(executable: script(body)).run(["run"])
            XCTFail("应当失败")
            return ""
        } catch let e as OfflineWorker.Failure { return e.reason }
    }

    func testLongOutputOnBothPipesDoesNotHang() async throws {
        let worker = OfflineWorker(executable: try script("seq 100000 >&2; seq 100000"))        // 每路约 600 KB，管道只有 64 KB
        let out = try await worker.run([])
        XCTAssertEqual(String(decoding: out, as: UTF8.self).split(separator: "\n").count, 100_000)
    }

    func testArgumentsArriveUnchanged() async throws {
        let worker = OfflineWorker(executable: try script("printf '%s|' \"$@\""), leading: ["--batch-worker"])
        let out = try await worker.run(["run", "/有 空格/\"引号\".mp3", "--quiet"])
        XCTAssertEqual(String(decoding: out, as: UTF8.self), "--batch-worker|run|/有 空格/\"引号\".mp3|--quiet|")
    }

    func testFailureGivesTheReasonMeantForTheUser() async throws {
        var reason = try await failure("echo Traceback >&2; echo '[错误] 旧的一条' >&2; echo '[错误] 语音识别模型还没有下载' >&2; exit 1")
        XCTAssertEqual(reason, "语音识别模型还没有下载")
        reason = try await failure("echo Traceback >&2; exit 7")
        XCTAssertEqual(reason, "离线进程意外退出（代码 7）")
        reason = try await failure("kill -9 $$")
        XCTAssertEqual(reason, "离线进程意外退出（代码 9）")
    }

    func testMissingProgramIsAFailureNotAHang() async throws {
        do {
            try await OfflineWorker(executable: dir.appendingPathComponent("没有").path).run([])
            XCTFail("应当失败")
        } catch let e as OfflineWorker.Failure { XCTAssertTrue(e.reason.hasPrefix("离线进程没能启动"), e.reason) }
    }

    func testStoppingItIsACancellation() async throws {
        let worker = OfflineWorker(executable: try script("exec sleep 30"))
        do {
            try await worker.run([]) { pid in kill(pid, SIGTERM) }
            XCTFail("应当中止")
        } catch is CancellationError {}
    }
}

@MainActor
final class EngineLauncherTests: TempDirCase {
    private func launcher(_ body: String, pace: Double = 0.01) throws -> EngineLauncher {
        let engine = try script("echo \"启动 muted=$VOICELOG_START_MUTED headless=$VOICELOG_HEADLESS parent=$VOICELOG_PARENT_PID\" >> $DIR/log\n" + body)
        return EngineLauncher(root: dir, command: (engine, []), pace: pace)
    }

    private var starts: Int { text("log").components(separatedBy: "启动").count - 1 }

    func testCrashedEngineIsStartedAgainAndAgain() async throws {
        let launcher = try launcher("exit 1")
        launcher.start()
        await eventually("反复拉起") { starts >= 4 }
        launcher.stop()
        try await Task.sleep(for: .milliseconds(300))
        let after = starts
        try await Task.sleep(for: .milliseconds(700))
        XCTAssertEqual(starts, after, "应用退出后不再拉起")
        XCTAssertTrue(text("log").contains("headless=1 parent=\(getpid())"))
    }

    func testStoppingTheAppLetsTheEngineFinishItsWork() async throws {
        let launcher = try launcher("trap 'echo 收尾 >> $DIR/log; exit 0' TERM\necho 就绪 >> $DIR/log\nwhile :; do sleep 0.05; done")
        launcher.start()
        launcher.start()
        await eventually("引擎起来") { text("log").contains("就绪") }
        launcher.stop()
        await eventually("引擎收尾") { text("log").contains("收尾") }
        XCTAssertEqual(starts, 1)
    }

    func testRestartWhilePausedStaysPaused() async throws {
        try publish(["muted": true])
        let launcher = try launcher("exit 1")
        launcher.start()
        await eventually("重新拉起") { starts >= 2 }
        launcher.stop()
        let lines = text("log").split(separator: "\n")
        XCTAssertTrue(lines[0].contains("muted= "), "应用刚打开时照常记录，不管上次退出前是否暂停")
        XCTAssertTrue(lines[1].contains("muted=1 "))
    }

    func testOldEngineIsWaitedForNotDoubled() async throws {
        try publish(["schema": 1])
        let launcher = try launcher("sleep 5")
        launcher.start()
        try await Task.sleep(for: .seconds(1))              // 留足时间：电脑忙的时候，多起的那个也得来得及露面
        XCTAssertEqual(starts, 0, "2.0 的引擎还在记录，再起一个会每句写两遍")
        try publish(["schema": 1, "heartbeat": Date().timeIntervalSince1970 - 10])
        await eventually("它停下后接手") { starts == 1 }
        launcher.stop()
    }

    func testAnotherRunningEngineIsCheckedLessOften() async throws {
        let launcher = try launcher("exit 3")
        launcher.start()
        await eventually("第一次") { starts == 1 }
        try await Task.sleep(for: .milliseconds(150))
        XCTAssertEqual(starts, 1)
        await eventually("过一阵再看一次") { starts == 2 }
        launcher.stop()
    }

    func testHotReloadExitCodeRestartsImmediately() async throws {
        let launcher = try launcher("exit 42", pace: 0.1)
        launcher.start()
        await eventually("热重载连续秒起") { starts >= 4 }
        launcher.stop()
    }
}
