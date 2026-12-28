import AppKit
import SwiftUI

/*
 * [INPUT]: 依赖 AppKit 的 NSWorkspace、NSOpenPanel；依赖 Engine 与 WorkshopEngine 造预览用的样例环境
 * [OUTPUT]: 对外提供 openLink、openFolder、openMicrophoneSettings、pickFolder，以及预览用的 View.sampled()
 * [POS]: 各页面共用的系统动作：打开网页、打开系统设置、选文件夹
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
@MainActor
func openLink(_ address: String) {
    if let url = URL(string: address) { NSWorkspace.shared.open(url) }
}

@MainActor
func openFolder(_ path: String) {
    guard !path.isEmpty else { return }
    NSWorkspace.shared.open(URL(fileURLWithPath: path))
}

@MainActor
func openMicrophoneSettings() {
    openLink("x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone")
}

/// 请用户选一个文件夹；取消时为空。
@MainActor
func pickFolder() -> String? {
    let panel = NSOpenPanel()
    panel.canChooseDirectories = true
    panel.canChooseFiles = false
    panel.canCreateDirectories = true
    panel.allowsMultipleSelection = false
    panel.prompt = "选择"
    return panel.runModal() == .OK ? panel.url?.path : nil
}

extension View {
    /// 预览用：配一份空的数据目录，不读真实日志，也不给正在运行的引擎发命令。
    @MainActor
    func sampled() -> some View {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("yanrang-preview")
        let engine = Engine(root: root, ticking: false)
        return environmentObject(engine).environmentObject(WorkshopEngine(engine: engine, worker: nil, root: root))
    }
}
