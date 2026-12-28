import os
import XCTest
@testable import YanRangUI

/*
 * [INPUT]: 依赖 Support 的临时目录与内存偏好；被测 RecordingInbox
 * [OUTPUT]: 可执行测试——外接盘的录音不漏拷、不重拷、不留半截，收件夹如实反映还有什么没做
 * [POS]: 离线工坊进料口的行为锚点；用普通文件夹扮演 U 盘，录音时刻一项用真的 exFAT 磁盘映像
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
        let steps = OSAllocatedUnfairLock(initialState: [[Int]]())
        let haul = inbox.collect(from: stick) { done, total in steps.withLock { $0.append([done, total]) } }
        XCTAssertEqual(haul, .init(copied: 2, problem: ""))
        XCTAssertEqual(steps.withLock { $0 }, [[0, 2], [1, 2]])
        XCTAssertEqual(names(inbox.waiting), ["REC_1.wav", "REC_2.MP3"])
        let copy = try FileManager.default.attributesOfItem(atPath: inbox.waiting[0].path)
        XCTAssertEqual([copy[.creationDate] as? Date, copy[.modificationDate] as? Date], [made, changed])

        try FileManager.default.removeItem(at: inbox.waiting[0])            // 转写完，副本删了
        XCTAssertEqual(inbox.collect(from: stick) { _, _ in }, .init(), "拷过的不再拷，哪怕副本已经不在")
        try record("RECORD/REC_1.wav", "b", size: 6000)                     // 录音笔用同一个名字录了新的
        XCTAssertEqual(inbox.collect(from: stick) { _, _ in }.copied, 1)
    }

    /// U 盘与录音笔多是 exFAT，系统从那里拷文件会把建立时刻换成修改时刻；没有内嵌时间的录音全靠它推算是几点开始录的。
    func testRecordingTimesSurviveTheTripFromARealStick() throws {
        let image = dir.appendingPathComponent("stick.dmg"), mount = dir.appendingPathComponent("mount")
        func hdiutil(_ args: String...) throws -> Bool {
            let p = Process()
            (p.executableURL, p.arguments) = (URL(fileURLWithPath: "/usr/bin/hdiutil"), args + ["-quiet"])
            try p.run()
            p.waitUntilExit()
            return p.terminationStatus == 0
        }
        guard try hdiutil("create", "-size", "10m", "-fs", "ExFAT", "-volname", "YANRANGTEST", image.path),
              try hdiutil("attach", image.path, "-nobrowse", "-mountpoint", mount.path) else { throw XCTSkip("这台电脑挂不上磁盘映像") }
        defer { _ = try? hdiutil("detach", mount.path, "-force") }
        let file = mount.appendingPathComponent("REC_1.mp3")
        try Data(repeating: 1, count: 5000).write(to: file)
        let made = Date(timeIntervalSince1970: 1_798_000_000), changed = made.addingTimeInterval(3600)
        try FileManager.default.setAttributes([.creationDate: made, .modificationDate: changed], ofItemAtPath: file.path)

        XCTAssertEqual(inbox.collect(from: mount) { _, _ in }, .init(copied: 1, problem: ""))
        let copy = try FileManager.default.attributesOfItem(atPath: XCTUnwrap(inbox.waiting.first).path)
        XCTAssertEqual([copy[.creationDate] as? Date, copy[.modificationDate] as? Date], [made, changed])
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
