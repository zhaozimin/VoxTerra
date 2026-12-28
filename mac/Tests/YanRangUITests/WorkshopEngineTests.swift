import XCTest
@testable import YanRangUI

/*
 * [INPUT]: 依赖 Support 的假离线进程、假引擎状态与内存偏好；被测 WorkshopEngine
 * [OUTPUT]: 可执行测试——排队、收件夹、中止、出错、退出后接着做、说话人改名与声纹名录
 * [POS]: 离线工坊数据中枢的行为锚点：录音只会转写完、或原样留着并说明原因
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
@MainActor
final class WorkshopEngineTests: TempDirCase {
    private let defaults = MemoryDefaults()

    /// 假的离线进程：run 时把每个录音记进 done，并按 --delete-source 删掉；名字带「坏」的留下，带「慢」的不停。
    private nonisolated static let runs = """
    if [[ "$1" == speakers ]]; then echo '[]'; exit 0; fi
    printf '%s\\n' "$*" >> $DIR/calls
    kept=""
    for a in "$@"; do case "$a" in
      *慢*) printf '{"running":true,"pid":%d,"heartbeat":%d,"files":["%s"],"stage":"transcribe","pct":0.42,"detail":"第 1 句"}' $$ $(date +%s) "$a" > $DIR/batch_state.json
            exec sleep 30 ;;
      *坏*) kept="$kept{\\"source\\":\\"$a\\",\\"reason\\":\\"文件打不开\\"}," ;;
      *.mp3) echo "$(basename "$a")" >> $DIR/done; [[ "$*" == *--delete-source* ]] && rm "$a" ;;
    esac; done
    echo "{\\"detail\\":\\"已写入 1 天的笔记，共 3 句\\",\\"warnings\\":[],\\"kept_sources\\":[${kept%,}]}"
    exit 0
    """

    private func workshop(_ body: String = runs, ready: Bool = true) throws -> WorkshopEngine {
        try publish(["model": ["ready": ready] as [String: Any]])
        let made = WorkshopEngine(engine: Engine(root: dir, ticking: false), worker: OfflineWorker(executable: try script(body)),
                                  root: dir, defaults: defaults)
        made.resume()
        return made
    }

    private func recording(_ path: String) throws -> URL { try write(String(repeating: "a", count: 5000), to: path) }

    private func done() -> [String] { text("done").split(separator: "\n").map(String.init) }

    func testPickedRecordingsAreDoneInTurnAndStayInPlace() async throws {
        let workshop = try workshop()
        workshop.handleDroppedURLs([try recording("甲.mp3"), try recording("说明.txt")])
        workshop.handleDroppedURLs([try recording("乙.mp3")])
        XCTAssertTrue(workshop.isRunning)
        XCTAssertEqual(workshop.queued, 1)
        await eventually("两批都做完") { !workshop.isRunning && done() == ["甲.mp3", "乙.mp3"] }
        XCTAssertTrue(exists("甲.mp3") && exists("乙.mp3"), "默认不删用户自己的录音")
        XCTAssertEqual([workshop.noticeBanner, workshop.lastError], ["已写入 1 天的笔记，共 3 句。", ""])
        XCTAssertTrue(text("calls").contains("--vault \(dir.path)/vault run \(dir.path)/甲.mp3 --quiet"))
        XCTAssertEqual(workshop.queued, 0)
    }

    func testRecordingsWaitForTheModel() async throws {
        try publish(["model": ["ready": false] as [String: Any]])
        let engine = Engine(root: dir, ticking: false)
        let workshop = WorkshopEngine(engine: engine, worker: OfflineWorker(executable: try script(Self.runs)), root: dir, defaults: defaults)
        workshop.resume()
        workshop.handleDroppedURLs([try recording("甲.mp3")])
        XCTAssertFalse(workshop.isRunning)
        XCTAssertTrue(workshop.noticeBanner.contains("下载好后"))
        try publish()
        engine.reload()
        await eventually("模型好了自己开始") { done() == ["甲.mp3"] && !workshop.isRunning }
    }

    func testStickIsImportedTranscribedAndCleanedUp() async throws {
        let workshop = try workshop()
        _ = try recording("录音笔/REC_1.mp3")
        _ = try recording("录音笔/REC_2坏.mp3")
        workshop.importRecordings(from: dir.appendingPathComponent("录音笔"))
        await eventually("拷完并转写") { !workshop.importing && !workshop.isRunning && done() == ["REC_1.mp3"] }
        XCTAssertTrue(exists("录音笔/REC_1.mp3"), "盘里的原件不动")
        XCTAssertTrue(exists("inbox/kept/REC_2坏.mp3"), "没转成的留给用户")
        XCTAssertEqual([workshop.waiting, workshop.kept, workshop.leftovers], [0, 1, 1])
        XCTAssertTrue(workshop.lastError.contains("REC_2坏.mp3：文件打不开"), workshop.lastError)
        XCTAssertTrue(text("calls").contains("--delete-source"))
        XCTAssertEqual(text("calls").split(separator: "\n").count, 1, "留下的不再反复转写")
    }

    func testCancelledInboxWaitsForTheUser() async throws {
        _ = try recording("inbox/REC_慢.mp3")
        let workshop = try workshop()
        await eventually("看到进度") { workshop.progress == 0.42 && workshop.detail == "第 1 句" }
        workshop.cancelBatchRun()
        await eventually("停下") { !workshop.isRunning }
        XCTAssertTrue(workshop.noticeBanner.hasPrefix("已中止"))
        XCTAssertEqual(workshop.lastError, "")
        XCTAssertEqual(workshop.leftovers, 1)

        let reopened = try self.workshop()
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertFalse(reopened.isRunning, "中止过的，重新打开应用也不自己开始")
        reopened.continueInbox()
        XCTAssertTrue(reopened.isRunning)
        reopened.stop()
    }

    func testFailedRunSaysWhyAndDoesNotRetryByItself() async throws {
        _ = try recording("inbox/REC_1.mp3")
        let workshop = try workshop("[[ \"$1\" == speakers ]] && exit 0\necho 一次 >> $DIR/calls\necho '[错误] 日志所在的磁盘没有连接' >&2; exit 1")
        await eventually("报出原因") { workshop.lastError == "日志所在的磁盘没有连接" }
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertEqual(text("calls"), "一次\n")
        XCTAssertEqual(workshop.waiting, 1)
    }

    func testPickedRecordingsSurviveQuittingTheApp() async throws {
        let first = try workshop()
        first.handleDroppedURLs([try recording("甲慢.mp3")])
        await eventually("开始做") { first.stage == "transcribe" }
        first.stop()
        try await Task.sleep(for: .milliseconds(300))

        let second = try workshop(Self.runs.replacingOccurrences(of: "*慢*", with: "*不会有*"))
        await eventually("重新打开后接着做") { done() == ["甲慢.mp3"] && !second.isRunning }
    }

    func testDeletedRecordingsAreSkipped() async throws {
        defaults.set([["\(dir.path)/不在了.mp3"], ["\(dir.path)/还在.mp3"]], forKey: "yr_batches")
        _ = try recording("还在.mp3")
        let workshop = try workshop()
        await eventually("只做还在的") { done() == ["还在.mp3"] && !workshop.isRunning }
        XCTAssertEqual(workshop.noticeBanner, "已写入 1 天的笔记，共 3 句。排队的录音里有 1 个已经不在原处，跳过了。")
        XCTAssertEqual(workshop.queued, 0)
    }

    func testWorkerLeftFromACrashIsFollowedNotDoubled() async throws {
        let stray = Process()
        stray.executableURL = URL(fileURLWithPath: "/bin/sleep")
        stray.arguments = ["30"]
        try stray.run()
        _ = try recording("inbox/REC_1.mp3")
        var state = try XCTUnwrap(contractObject("worker.json")["state"] as? [String: Any])
        state["pid"] = Int(stray.processIdentifier)
        state["heartbeat"] = Date().timeIntervalSince1970
        try write(json: state, to: "batch_state.json")

        let workshop = try workshop()
        XCTAssertTrue(workshop.isRunning)
        await eventually("看到它的进度") { workshop.progress == 0.42 && workshop.detail == "已写下 12 / 30 句" }
        XCTAssertEqual(text("calls"), "", "它还在做，不能再起一个")
        stray.terminate()
        await eventually("它结束后接手") { done() == ["REC_1.mp3"] && !workshop.isRunning }
    }

    func testEditingADayAndTheVoiceList() async throws {
        let workshop = try workshop("""
        [[ "$1" == speakers ]] && { echo '[{"id":"me","name":"我","role":"self","sample_count":6}]'; exit 0; }
        printf '%s\\n' "$*" >> $DIR/calls; echo '{}'
        """)
        await eventually("读出名录") { workshop.contacts == [EnrolledSpeaker(id: "me", name: "我", role: "self", sample_count: 6)] }
        workshop.renameSpeaker(dateKey: "2026-12-25", fromID: "cluster:A", toName: "老王")
        XCTAssertTrue(workshop.editing)
        workshop.claimSpeaker(dateKey: "2026-12-25", fromID: "cluster:B")       // 上一次还没改完，不接受
        await eventually("改完") { !workshop.editing }
        workshop.claimSpeaker(dateKey: "2026-12-25", fromID: "cluster:B")
        await eventually("改完") { !workshop.editing }
        workshop.toggleHideSpeaker(dateKey: "2026-12-25", speakerID: "ambient", currentlyHidden: true)
        await eventually("改完") { !workshop.editing }
        workshop.renameContact(id: "ab12", to: "  老李 ")
        await eventually("改完") { !workshop.editing }
        workshop.renameContact(id: "ab12", to: "  ")
        workshop.deleteContact(id: "ab12", name: "老李")
        await eventually("改完") { !workshop.editing }
        let vault = "--vault \(dir.path)/vault"
        XCTAssertEqual(text("calls").split(separator: "\n").map(String.init), [
            "\(vault) rename --date 2026-12-25 --from cluster:A --to 老王",
            "\(vault) rename --date 2026-12-25 --from cluster:B --to 我 --as-self",
            "\(vault) hide --date 2026-12-25 --speaker ambient --unhide",
            "\(vault) rename-contact --id ab12 --to 老李",
            "\(vault) delete-speaker --id ab12",
        ])
        XCTAssertEqual(workshop.noticeBanner, "已删除「老李」的声纹。")
    }

    func testRealWorkerOutputIsUnderstood() async throws {
        let agreed = try contractObject("worker.json")
        try write(json: XCTUnwrap(agreed["run"]), to: "run.json")
        try write(json: XCTUnwrap(agreed["speakers"]), to: "speakers.json")
        _ = try recording("inbox/REC_1.mp3")
        let workshop = try workshop("[[ \"$1\" == speakers ]] && cat $DIR/speakers.json || { cat $DIR/run.json; rm $DIR/inbox/*.mp3; }")
        await eventually("做完") { !workshop.isRunning && workshop.noticeBanner == "已写入 1 天的笔记，共 30 句。" }
        XCTAssertEqual(workshop.lastError, "有录音没能完整转成文字，原件都留着：\nREC_20261225_110000.MP3：文件打不开")
        await eventually("名录") { workshop.contacts.map(\.name) == ["我"] }
    }
}
