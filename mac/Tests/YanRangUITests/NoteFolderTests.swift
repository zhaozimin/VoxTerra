import XCTest
@testable import YanRangUI

/*
 * [INPUT]: 依赖 Support 的临时目录；被测 Day、NoteFolder
 * [OUTPUT]: 可执行测试——日期换算不受时区影响、日志行的识别、搜索
 * [POS]: 界面读笔记的行为锚点
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
final class NoteFolderTests: TempDirCase {
    func testDayKeysRoundTrip() throws {
        for key in ["2026-01-01", "2026-03-08", "2026-11-01", "2028-02-29", "2026-12-31"] {
            XCTAssertEqual(Day.key(try XCTUnwrap(Day.date(key))), key)
        }
        XCTAssertNil(Day.date("读书笔记"))
    }

    func testTodayFollowsTheGivenZone() {
        let honolulu = Day.today(in: "Pacific/Honolulu"), kiritimati = Day.today(in: "Pacific/Kiritimati")
        XCTAssertLessThan(honolulu, kiritimati, "两地恰好相差二十四小时，永远不是同一天")
        XCTAssertEqual(Day.today(in: "没有这个时区"), Day.today())
    }

    func testOnlyLogLinesAreTaken() {
        let note = """
        # 2026-12-28 语音日志

        随手写的一段
        - **09:00** 第一句
        - **09:00** 第一句
        - **10:20:30** [老王] 带秒的 **加粗** 内容
            - 批注
        - **重点** 不是时间
        - **9:00** 位数不对
        - **11:00**\u{20}
        """
        let lines = NoteFolder.parse(note, day: "2026-12-28")
        XCTAssertEqual(lines.map(\.time), ["09:00", "09:00", "10:20:30"])
        XCTAssertEqual(lines.last?.text, "[老王] 带秒的 **加粗** 内容")
        XCTAssertEqual(Set(lines.map(\.id)).count, 3, "同一分钟说了两遍，也是两行")
    }

    func testDaysIgnoreOtherFiles() throws {
        for name in ["2026-12-28.md", "2026-12-01.md", "2026-13-40.md", "读书笔记.md", "2026-12-02.txt"] { try write("", to: name) }
        XCTAssertEqual(NoteFolder(root: dir).days(), ["2026-12-28", "2026-12-01"])
        XCTAssertEqual(NoteFolder(root: dir.appendingPathComponent("没有这里")).days(), [])
    }

    func testSearchFindsAnyCaseNewestFirst() async throws {
        try write("- **09:00** 今天用 Claude 写代码\n- **09:01** 别的事\n", to: "2026-12-28.md")
        try write("- **09:00** claude 很好\n", to: "2026-12-01.md")
        try write("claude 写在日志行之外\n", to: "2026-12-05.md")
        let found = await NoteFolder(root: dir).search("CLAUDE")
        XCTAssertEqual(found.map(\.day), ["2026-12-28", "2026-12-01"])
        XCTAssertEqual(found.first?.lines.map(\.text), ["今天用 Claude 写代码"])
        XCTAssertEqual(Set(found.flatMap(\.lines).map(\.id)).count, 2, "两天里同一分钟的第一句，也是两行")
    }
}
