import SwiftUI

/*
 * [INPUT]: 依赖 Engine 的 lines(on:)/search/todayKey/days/notesVersion、CalendarView、card()、Color 令牌
 * [OUTPUT]: 对外提供 HistoryView（日历选日 + 全历史搜索）
 * [POS]: 历史页（搜索置顶 + 左历右容）。没有挑过日子时跟着今天走；笔记一有变化就重读正在看的这一页
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

private struct LineList: View {
    let lines: [LogLine]
    var body: some View {
        // 倒序展示：最新说的话排最上面，与首页实时流保持一致
        ForEach(Array(lines.reversed())) { line in
            HStack(alignment: .top, spacing: 12) {
                Text(line.time)
                    .font(.system(size: 14, design: .monospaced)).monospacedDigit()
                    .foregroundStyle(Color.textTertiary).frame(width: 72, alignment: .leading)
                Text(line.text).font(.system(size: 15.5)).textSelection(.enabled)
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 20).padding(.vertical, 10)
            Divider().opacity(0.4)
        }
    }
}

struct HistoryView: View {
    /// 这一页要读什么；任何一项变了就重读。
    private struct Wanted: Equatable { let day: String, words: String, notes: Int }

    @EnvironmentObject var engine: Engine
    @State private var picked: String?              // 没挑过日子时为空：跟着今天走，过了午夜自动翻到新的一天
    @State private var query = ""
    @State private var opened: DayLines?            // 读出来的那一天
    @State private var found: [DayLines]?           // 搜到的；还没搜完时为空

    private var day: String { picked ?? engine.todayKey }
    private var words: String { query.trimmingCharacters(in: .whitespaces) }

    var body: some View {
        VStack(spacing: 14) {
            // 搜索：置顶通栏
            HStack(spacing: 8) {
                Image(systemName: "magnifyingglass").font(.system(size: 14)).foregroundStyle(Color.textTertiary)
                TextField("搜索全部历史…", text: $query)
                    .font(.system(size: 15))
                    .textFieldStyle(.plain)
            }
            .padding(.horizontal, 14).frame(height: 40)
            .background(RoundedRectangle(cornerRadius: 8).fill(Color.card))
            .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.hairline, lineWidth: 1))

            HStack(alignment: .top, spacing: 16) {
                // 左：放大的日历 + 今天
                VStack(spacing: 10) {
                    CalendarView(selected: Binding(get: { day }, set: { picked = $0 }), today: engine.todayKey, logDays: engine.days)
                    Button { picked = nil } label: {
                        Text("今天").font(.system(size: 14.5, weight: .medium)).frame(maxWidth: .infinity)
                    }
                    .controlSize(.large).clickable()
                }
                .fixedSize(horizontal: true, vertical: false)

                // 右：当天记录 / 搜索结果（保留内部滚动）
                VStack(spacing: 0) {
                    if words.isEmpty { dayPanel } else { searchPanel }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
                .card()
            }
        }
        .padding(.horizontal, 20).padding(.bottom, 20).padding(.top, 4)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color.appBg)
        .task(id: Wanted(day: day, words: words, notes: engine.notesVersion)) { await load() }
        .onChange(of: words) { found = nil }
    }

    private func load() async {
        if words.isEmpty {
            let lines = await engine.lines(on: day)
            if !Task.isCancelled { opened = DayLines(day: day, lines: lines) }
        } else {
            try? await Task.sleep(for: .milliseconds(200))      // 等手停一停，不为打到一半的字去翻遍全部笔记
            let hits = Task.isCancelled ? [] : await engine.search(words)
            if !Task.isCancelled { found = hits }
        }
    }

    @ViewBuilder private var dayPanel: some View {
        let lines = opened?.lines ?? []
        HStack {
            Image(systemName: "calendar").foregroundStyle(Color.textTertiary)
            Text(opened?.day ?? day).font(.system(size: 16, weight: .semibold))
            Spacer()
            Text("\(lines.count) 条")
                .font(.system(size: 13)).foregroundStyle(Color.textSecondary)
                .padding(.horizontal, 9).padding(.vertical, 3)
                .background(Capsule().fill(Color.sunken))
        }
        .padding(.horizontal, 20).padding(.vertical, 12)
        Divider()
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 0) {
                if lines.isEmpty { note("这一天没有记录。") } else { LineList(lines: lines) }
            }
        }
        .id(opened?.day)            // 换一天就回到顶部
    }

    @ViewBuilder private var searchPanel: some View {
        let hits = found ?? []
        HStack(spacing: 8) {
            Image(systemName: "magnifyingglass").foregroundStyle(Color.textTertiary)
            Text(found == nil ? "正在找…" : "找到 \(hits.reduce(0) { $0 + $1.lines.count }) 行 · \(hits.count) 天")
                .font(.system(size: 16, weight: .semibold))
            Spacer()
        }
        .padding(.horizontal, 20).padding(.vertical, 12)
        Divider()
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 0) {
                if found?.isEmpty == true { note("没有匹配的记录。") }
                ForEach(hits) { group in
                    Text(group.day)
                        .font(.system(size: 13.5, weight: .medium)).foregroundStyle(Color.textSecondary)
                        .padding(.horizontal, 20).padding(.vertical, 7)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(Color.sunken)
                    LineList(lines: group.lines)
                }
            }
        }
    }

    private func note(_ text: String) -> some View {
        Text(text).font(.system(size: 15)).foregroundStyle(Color.textTertiary)
            .frame(maxWidth: .infinity).padding(.vertical, 40)
    }
}

#Preview {
    HistoryView().sampled().frame(width: 1000, height: 700)
}
