import SwiftUI

/*
 * [INPUT]: 依赖 SwiftUI、NoteFolder.swift 的 Day(日期代号与历法)、Color 令牌、card() 修饰器
 * [OUTPUT]: 对外提供 CalendarView（月历选择器，带年/月下拉、记录红点）
 * [POS]: HistoryView 的左栏日历。日期全程用 "yyyy-MM-dd" 代号进出，今天是哪天由调用者说了算
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

struct CalendarView: View {
    @Binding var selected: String
    let today: String
    let logDays: Set<String>          // 有记录的日子 → 红点
    var cell: CGFloat = 42

    @State private var shown = Date()   // 当前显示的月份（该月任意一天）

    private let cal = Day.calendar
    private let weekdays = ["日", "一", "二", "三", "四", "五", "六"]
    private var years: [Int] { Array(2015...(cal.component(.year, from: Date()) + 1)) }

    // 6×7 网格：含相邻月补位
    private var grid: [Date] {
        let first = cal.date(from: cal.dateComponents([.year, .month], from: shown))!
        let lead = cal.component(.weekday, from: first) - cal.firstWeekday
        return (0..<42).map { cal.date(byAdding: .day, value: $0 - lead, to: first)! }
    }

    private func setMonth(year: Int, month: Int) {
        shown = cal.date(from: DateComponents(year: year, month: month, day: 1))!
    }

    private func follow(_ day: String) { shown = Day.date(day) ?? shown }

    var body: some View {
        let grid = grid, years = years
        let year = cal.component(.year, from: shown), month = cal.component(.month, from: shown)
        VStack(spacing: 14) {
            // 年/月下拉（居中）
            HStack(spacing: 8) {
                Picker("月份", selection: Binding(get: { month }, set: { setMonth(year: year, month: $0) })) {
                    ForEach(1...12, id: \.self) { Text("\($0) 月").tag($0) }
                }
                .labelsHidden().pickerStyle(.menu).fixedSize().clickable()

                Picker("年份", selection: Binding(
                    get: { min(years.last!, max(years.first!, year)) },
                    set: { setMonth(year: $0, month: month) }
                )) {
                    ForEach(years, id: \.self) { Text(String($0)).tag($0) }
                }
                .labelsHidden().pickerStyle(.menu).fixedSize().clickable()
            }
            .frame(maxWidth: .infinity)

            // 星期表头
            HStack(spacing: 0) {
                ForEach(weekdays, id: \.self) { w in
                    Text(w).font(.system(size: 13.5, weight: .medium)).foregroundStyle(Color.textTertiary)
                        .frame(width: cell, height: 26)
                }
            }

            // 日期网格
            VStack(spacing: 2) {
                ForEach(0..<6, id: \.self) { row in
                    HStack(spacing: 0) {
                        ForEach(0..<7, id: \.self) { col in
                            dayCell(grid[row * 7 + col], inMonth: cal.component(.month, from: grid[row * 7 + col]) == month)
                        }
                    }
                }
            }
        }
        .padding(14)
        .card(12)
        .onAppear { follow(selected) }
        .onChange(of: selected) { _, new in follow(new) }   // 外部改日期(如「今天」)时，月份跟着跳过去；点到相邻月也翻过去
    }

    private func dayCell(_ date: Date, inMonth: Bool) -> some View {
        let key = Day.key(date), isToday = key == today, isSel = key == selected
        return Button { selected = key } label: {
            ZStack {
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(isSel ? Color.brand : .clear)
                Text("\(cal.component(.day, from: date))")
                    .font(.system(size: 15, weight: isToday || isSel ? .semibold : .regular))
                    .foregroundStyle(dayColor(inMonth: inMonth, isToday: isToday, isSel: isSel))
                // 有记录红点（选中时藏起，避免压在红底上）
                if logDays.contains(key) && !isSel {
                    Circle().fill(Color.brand).frame(width: 4, height: 4)
                        .offset(y: cell / 2 - 7)
                }
            }
            .frame(width: cell, height: cell)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(key + (logDays.contains(key) ? "，有记录" : ""))
        .clickable()
    }

    // 选中=白字（今天选中=黑字，红底上更醒目）；今天未选=红字；普通=主/次色
    private func dayColor(inMonth: Bool, isToday: Bool, isSel: Bool) -> Color {
        if isSel { return isToday ? .black : .white }
        if isToday { return .brand }
        return inMonth ? .appFg : Color.textTertiary.opacity(0.55)
    }
}
