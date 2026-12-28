import XCTest
@testable import YanRangUI

/*
 * [INPUT]: 依赖 Support 的临时目录与内存偏好；被测 RecordingInbox
 * [OUTPUT]: 可执行测试——外接盘的录音不漏拷、不重拷、不留半截，收件夹如实反映还有什么没做
 * [POS]: 离线工坊进料口的行为锚点；用普通文件夹扮演 U 盘
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
final class RecordingInboxTests: TempDirCase {
    private let defaults = MemoryDefaults()
    private var stick: URL { dir.appendingPathComponent("录音笔") }
    private var inbox: RecordingInbox { RecordingInbox(folder: dir.appendingPathComponent("inbox"), defaults: defaults) }

    private func record(_ name: String, _ mark: Character = "a", size: Int = 5000) throws {
        try write(String(repeating: mark, count: size), to: "录音笔/\(name)")
    }

    private func names(_ files: [URL]) -> [String] { files.map(\.lastPathComponent) }

    func testEveryNewRecordingIsCopiedOnceWithItsDates() throws {
        try record("RECORD/REC_2.MP3")
        try record("RECORD/REC_1.wav")
        try record("说明.txt")
        try record(".Trashes/REC_0.mp3")
        try record("空的.mp3", size: 100)
        let made = Date(timeIntervalSince1970: 1_798_000_000), changed = made.addingTimeInterval(3600)
        try FileManager.default.setAttributes([.creationDate: made, .modificationDate: changed],
                                              ofItemAtPath: stick.appendingPathComponent("RECORD/REC_1.wav").path)
        var steps: [[Int]] = []
        let lock = NSLock()
        let haul = inbox.collect(from: stick) { done, total in lock.withLock { steps.append([done, total]) } }
        XCTAssertEqual(haul, .init(copied: 2, problem: ""))
        XCTAssertEqual(steps, [[0, 2], [1, 2]])
        XCTAssertEqual(names(inbox.waiting), ["REC_1.wav", "REC_2.MP3"])
        let copy = try FileManager.default.attributesOfItem(atPath: inbox.waiting[0].path)
        XCTAssertEqual([copy[.creationDate] as? Date, copy[.modificationDate] as? Date], [made, changed])

        try FileManager.default.removeItem(at: inbox.waiting[0])            // 转写完，副本删了
        XCTAssertEqual(inbox.collect(from: stick) { _, _ in }, .init(), "拷过的不再拷，哪怕副本已经不在")
        try record("RECORD/REC_1.wav", "b", size: 6000)                     // 录音笔用同一个名字录了新的
        XCTAssertEqual(inbox.collect(from: stick) { _, _ in }.copied, 1)
    }

    func testRecordingsWithTheSameNameAreBothKept() throws {
        try record("A/REC.mp3", "a")
        try record("B/REC.mp3", "b", size: 6000)
        XCTAssertEqual(inbox.collect(from: stick) { _, _ in }.copied, 2)
        XCTAssertEqual(Set(names(inbox.waiting)), ["REC.mp3", "REC 2.mp3"])
    }

    func testUnreadableRecordingIsTriedAgainNextTime() throws {
        try record("REC_1.mp3")
        try record("REC_2.mp3")
        let locked = stick.appendingPathComponent("REC_1.mp3").path
        try FileManager.default.setAttributes([.posixPermissions: 0], ofItemAtPath: locked)
        let first = inbox.collect(from: stick) { _, _ in }
        XCTAssertEqual(first.copied, 1)
        XCTAssertTrue(first.problem.hasPrefix("REC_1.mp3："), first.problem)
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: inbox.folder.path), ["REC_2.mp3"], "不留半截文件")

        try FileManager.default.setAttributes([.posixPermissions: 0o644], ofItemAtPath: locked)
        XCTAssertEqual(inbox.collect(from: stick) { _, _ in }, .init(copied: 1, problem: ""))
    }

    func testStickThatCannotBeReadIsNotCalledEmpty() throws {
        try record("REC_1.mp3")
        try FileManager.default.setAttributes([.posixPermissions: 0], ofItemAtPath: stick.path)
        defer { try? FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: stick.path) }
        let haul = inbox.collect(from: stick) { _, _ in }
        XCTAssertEqual(haul.copied, 0)
        XCTAssertFalse(haul.problem.isEmpty)
    }

    func testHalfCopiesFromLastTimeAreSweptAway() throws {
        try write("半截", to: "inbox/.1234.part")
        try record("REC_1.mp3")
        _ = inbox.collect(from: stick) { _, _ in }
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: inbox.folder.path), ["REC_1.mp3"])
    }

    func testKeepingMovesTheRecordingOutOfTheQueue() throws {
        for _ in 0..<2 {
            let file = try write("内容", to: "inbox/REC_1.mp3")
            inbox.keep(file)
        }
        XCTAssertEqual(inbox.waiting, [])
        XCTAssertEqual(Set(names(inbox.kept)), ["REC_1.mp3", "REC_1 2.mp3"])
    }
}
