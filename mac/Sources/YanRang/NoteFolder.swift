import Foundation

/*
 * [INPUT]: 依赖 Foundation；读保存位置里的 yyyy-MM-dd.md
 * [OUTPUT]: 对外提供 Day(日期代号与日历日期互换)、LogLine、DayLines、NoteFolder(按天读、列出有笔记的日子、全文搜索)
 * [POS]: 界面读笔记的唯一入口，只读不写；读盘都在后台线程，由 Engine 与 HistoryView 调用
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

/// 一天的代号 "yyyy-MM-dd" 与日历日期互换。日历格子只是日期、不带时刻，
/// 所以固定用公历和 UTC：换算不受系统的区域、历法、时区与夏令时影响。
enum Day {
    static let calendar: Calendar = {
        var c = Calendar(identifier: .gregorian)
        c.timeZone = .gmt
        c.firstWeekday = 1
        return c
    }()

    static func key(_ date: Date) -> String { key(date, calendar) }

    static func date(_ key: String) -> Date? {
        let p = key.split(separator: "-").compactMap { Int($0) }
        return p.count == 3 ? calendar.date(from: DateComponents(year: p[0], month: p[1], day: p[2])) : nil
    }

    /// 某个时区的今天；名字为空或不认识时，用这台电脑的时区。
    static func today(in zone: String = "") -> String {
        var c = Calendar(identifier: .gregorian)
        c.timeZone = TimeZone(identifier: zone) ?? .current
        return key(Date(), c)
    }

    private static func key(_ date: Date, _ calendar: Calendar) -> String {
        let p = calendar.dateComponents([.year, .month, .day], from: date)
        return String(format: "%04d-%02d-%02d", p.year!, p.month!, p.day!)
    }
}

struct LogLine: Identifiable, Equatable, Sendable {
    let id: String      // 日期、序号加时间：内容没变时列表不重建；几天的行排在一张列表里也不重名
    let time: String
    let text: String
}

struct DayLines: Identifiable, Equatable, Sendable {
    let day: String
    let lines: [LogLine]
    var id: String { day }
}

struct NoteFolder: Equatable, Sendable {
    let root: URL

    private func file(_ day: String) -> URL { root.appendingPathComponent(day + ".md") }

    func lines(on day: String) async -> [LogLine] { Self.lines(in: file(day)) }

    /// 有笔记的日子。
    func days() -> Set<String> {
        let files = (try? FileManager.default.contentsOfDirectory(at: root, includingPropertiesForKeys: nil)) ?? []
        return Set(files.filter { $0.pathExtension == "md" }.map { $0.deletingPathExtension().lastPathComponent }
            .filter { Day.date($0).map(Day.key) == $0 })
    }

    /// 全部笔记里含有这些字的行，新的日子在前。不分大小写。任务取消时立刻停下。
    func search(_ words: String) async -> [DayLines] {
        var found: [DayLines] = []
        for day in days().sorted(by: >) {
            if Task.isCancelled { return [] }
            guard let text = try? String(contentsOf: file(day), encoding: .utf8),
                  text.localizedStandardContains(words) else { continue }
            let hits = Self.parse(text, day: day).filter { $0.text.localizedStandardContains(words) }
            if !hits.isEmpty { found.append(DayLines(day: day, lines: hits)) }
        }
        return found
    }

    static func lines(in file: URL) -> [LogLine] {
        (try? String(contentsOf: file, encoding: .utf8)).map { parse($0, day: file.deletingPathExtension().lastPathComponent) } ?? []
    }

    /// 日志行写作 "- **HH:MM** 文字" 或 "- **HH:MM:SS** 文字"，其余是标题或用户自己写的内容。
    static func parse(_ text: String, day: String) -> [LogLine] {
        var lines: [LogLine] = []
        for raw in text.split(whereSeparator: \.isNewline) where raw.hasPrefix("- **") {
            let rest = raw.dropFirst(4)
            guard let end = rest.range(of: "** "), end.upperBound < rest.endIndex else { continue }
            let time = rest[..<end.lowerBound], parts = time.split(separator: ":", omittingEmptySubsequences: false)
            guard parts.count == 2 || parts.count == 3, parts.allSatisfy({ $0.count == 2 && $0.allSatisfy(\.isNumber) })
            else { continue }
            lines.append(LogLine(id: "\(day)-\(lines.count)-\(time)", time: String(time), text: String(rest[end.upperBound...])))
        }
        return lines
    }
}
