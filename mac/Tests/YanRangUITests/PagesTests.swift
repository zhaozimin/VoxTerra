import SwiftUI
import XCTest
@testable import YanRangUI

/*
 * [INPUT]: 依赖 Support 的假引擎状态与样例；被测六个页面、托盘、朗读浮层
 * [OUTPUT]: 可执行测试——每一页在「没有数据」「一切正常」「出了问题」三种状态下都画得出来，每种问题在外壳上都有提示条，
 *           在历史页打字能搜到每一天的每一句
 * [POS]: 界面层的冒烟测试。设了 YANRANG_SNAPSHOT_DIR 时顺便把每一页存成 PNG，供人看效果
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
@MainActor
final class PagesTests: TempDirCase {
    private func pages(_ engine: Engine, _ workshop: WorkshopEngine) -> [(String, AnyView, CGSize)] {
        let window = CGSize(width: 1100, height: 750)
        func page(_ view: some View) -> AnyView { AnyView(view.environmentObject(engine).environmentObject(workshop)) }
        let settings = SettingsTab.allCases.map { tab in
            ("设置-\(tab.title)", page(SettingsView(page: .constant(.settings), tab: .constant(tab))), window)
        }
        return [
            ("首页", page(HomeView(page: .constant(.home), settingsTab: .constant(.lang))), window),
            ("外壳", page(RootView()), window),
            ("历史", page(HistoryView()), window),
            ("离线工坊", page(WorkshopView(page: .constant(.workshop), settingsTab: .constant(.lang))), window),
            ("声纹名录", page(ContactsVoiceView()), window),
            ("关于", page(AboutView()), window),
            ("朗读", page(MicEnrollOverlay(enrollment: Enrollment(name: "我", targetSec: 20, voicedSec: 7.5, level: 0.6))), window),
            ("托盘", page(TrayView()), CGSize(width: 312, height: 420)),
        ] + settings
    }

    private func draw(_ state: String, _ engine: Engine, _ workshop: WorkshopEngine, only: String? = nil) async throws {
        let folder = ProcessInfo.processInfo.environment["YANRANG_SNAPSHOT_DIR"].map { URL(fileURLWithPath: $0) }
        for (name, view, size) in pages(engine, workshop) where only == nil || only == name {
            let host = NSHostingView(rootView: view.frame(width: size.width, height: size.height).background(Color.appBg))
            host.frame = CGRect(origin: .zero, size: size)
            let window = NSWindow(contentRect: host.frame, styleMask: .borderless, backing: .buffered, defer: false)
            window.isReleasedWhenClosed = false
            window.contentView = host
            host.layoutSubtreeIfNeeded()
            try await Task.sleep(for: .milliseconds(folder == nil ? 20 : 300))          // 让 onAppear 与 task 跑起来
            host.layoutSubtreeIfNeeded()
            let picture = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
            host.cacheDisplay(in: host.bounds, to: picture)
            XCTAssertGreaterThan(host.fittingSize.width, 0, name)
            if let folder {
                try picture.representation(using: .png, properties: [:])?.write(to: folder.appendingPathComponent("\(state)-\(name).png"))
            }
            window.close()
        }
    }

    private func make() throws -> (Engine, WorkshopEngine) {
        let engine = Engine(root: dir, ticking: false)
        return (engine, WorkshopEngine(engine: engine, worker: nil, root: dir, defaults: MemoryDefaults()))
    }

    func testPagesWithoutAnyData() async throws {
        let (engine, workshop) = try make()
        try await draw("空", engine, workshop)
    }

    func testPagesWhenAllIsWell() async throws {
        let lines = (0..<40).map { String(format: "- **%02d:%02d** 第 %d 句话，说得长一些，看看折行以后好不好读。", 9 + $0 / 6, $0 % 6 * 10, $0 + 1) }
        try write("# 2026-12-28 语音日志\n\n" + lines.joined(separator: "\n") + "\n", to: "vault/2026-12-28.md")
        try write(json: contract("session.json"), to: "vault/.meta/2026-12-25.session.json")
        try write("", to: "vault/.meta/clips/20261225-230000/cluster_A_1.wav")
        try publish(["today_key": "2026-12-28", "today_file": dir.appendingPathComponent("vault/2026-12-28.md").path,
                     "model": ["dl_id": NSNull(), "result": ""] as [String: Any]])
        let (engine, workshop) = try make()
        await eventually("读出笔记与批次") { engine.today.count == 40 && workshop.sessions.count == 1 }
        try await draw("正常", engine, workshop)
    }

    func testPagesWhenThereIsTrouble() async throws {
        try write(String(repeating: "a", count: 5000), to: "inbox/REC_1.mp3")
        try publish(["issue": ["code": "model_missing", "detail": ""], "speaker": ["enrolled": false],
                     "model": ["ready": false, "downloaded": [String](), "dl_id": NSNull()] as [String: Any]])
        let (engine, workshop) = try make()
        workshop.resume()
        workshop.lastError = "有录音没能完整转成文字，原件都留着：\nREC_20261225_110000.MP3：文件打不开"
        workshop.noticeBanner = "已写入 1 天的笔记，共 30 句。"
        try await draw("故障", engine, workshop)
    }

    func testEveryIssueHasAStrip() async throws {
        for (code, detail) in [("mic_denied", ""), ("on_fallback", "/Volumes/日志盘/日志"), ("mic_substitute", "会议麦克风"), ("not_saved", "磁盘已满")] {
            try publish(["issue": ["code": code, "detail": detail]])
            let (engine, workshop) = try make()
            XCTAssertNotNil(engine.issue, code)
            try await draw("提示-\(code)", engine, workshop, only: "外壳")
        }
        try publish(["update": [
            "mode": "force", "latest": "3.0", "force_title": "架构升级", "force_message": "请更新至 v3.0",
            "can_self_update": true, "stage": "idle",
        ] as [String: Any]])
        let (engine, workshop) = try make()
        XCTAssertTrue(engine.updateInfo.isForced)
        try await draw("强更", engine, workshop, only: "外壳")
        try await draw("强更", engine, workshop, only: "托盘")

        try publish(["update": [
            "mode": "hot_patch", "latest": NSNull(), "patch_id": "2.2-p0",
            "patch_available": "2.2-p1", "patch_notes": "修复热词纠偏并优化切句断句",
            "stage": "idle", "can_self_update": true,
        ] as [String: Any]])
        let (hpEngine, hpWorkshop) = try make()
        try await draw("热更", hpEngine, hpWorkshop, only: "关于")

        try publish(["update": [
            "mode": "optional", "latest": "2.3", "stage": "downloading", "pct": 48, "can_self_update": true,
        ] as [String: Any]])
        let (dlEngine, dlWorkshop) = try make()
        try await draw("下载中", dlEngine, dlWorkshop, only: "关于")
    }

    /// 真的往搜索框里打字：右边换成搜到的内容，清空以后回到正在看的那一天。
    /// 两天的第一句都在 09:00，两句都要画出来。
    func testTypingSearchesTheWholeHistory() async throws {
        try write("- **09:00** 今天用 Claude 写代码\n- **09:01** 别的事\n", to: "vault/2026-12-28.md")
        try write("- **09:00** claude 很好\n", to: "vault/2026-12-01.md")
        try publish(["today_key": "2026-12-28", "today_file": dir.appendingPathComponent("vault/2026-12-28.md").path])
        let (engine, _) = try make()
        let host = NSHostingView(rootView: HistoryView().environmentObject(engine).frame(width: 1000, height: 700))
        host.frame = CGRect(x: 0, y: 0, width: 1000, height: 700)
        let window = NSWindow(contentRect: host.frame, styleMask: .borderless, backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.close() }
        let title = CGRect(x: 370, y: 62, width: 600, height: 34), content = CGRect(x: 370, y: 110, width: 600, height: 560)

        await eventually("读完全部笔记并打开今天") { engine.days.count == 2 && colors(host, content) > 1 }
        let today = [pixels(host, title), pixels(host, content)]
        let field = try XCTUnwrap(textField(in: host))
        window.makeFirstResponder(field)
        let editor = try XCTUnwrap(field.currentEditor() as? NSTextView)
        editor.insertText("CLAUDE", replacementRange: NSRange(location: NSNotFound, length: 0))
        await eventually("换成搜索结果") {          // 还在找的时候，标题下面是空的
            pixels(host, title) != today[0] && colors(host, content) > 1 && pixels(host, content) != today[1]
        }
        XCTAssertGreaterThan(colors(host, CGRect(x: 460, y: 208, width: 200, height: 26)), 1, "第二天的那一句没有画出来")
        editor.setSelectedRange(NSRange(location: 0, length: editor.string.utf16.count))
        editor.deleteBackward(nil)
        await eventually("回到今天") { [pixels(host, title), pixels(host, content)] == today }
    }

    private func textField(in view: NSView) -> NSTextField? {
        (view as? NSTextField) ?? view.subviews.lazy.compactMap { self.textField(in: $0) }.first
    }

    private func pixels(_ view: NSView, _ area: CGRect) -> Data {
        view.layoutSubtreeIfNeeded()
        guard let picture = view.bitmapImageRepForCachingDisplay(in: area) else { return Data() }
        view.cacheDisplay(in: area, to: picture)
        return picture.bitmapData.map { Data(bytes: $0, count: picture.bytesPerPlane) } ?? Data()
    }

    /// 这块地方有几种颜色：只有一种，就是什么都没画。
    private func colors(_ view: NSView, _ area: CGRect) -> Int {
        pixels(view, area).withUnsafeBytes { Set($0.bindMemory(to: UInt32.self)).count }
    }
}
