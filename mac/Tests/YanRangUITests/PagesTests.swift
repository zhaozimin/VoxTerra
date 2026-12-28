import SwiftUI
import XCTest
@testable import YanRangUI

/*
 * [INPUT]: 依赖 Support 的假引擎状态与样例；被测六个页面、托盘、朗读浮层
 * [OUTPUT]: 可执行测试——每一页在「没有数据」「一切正常」「出了问题」三种状态下都画得出来，每种问题在外壳上都有提示条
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
    }
}
