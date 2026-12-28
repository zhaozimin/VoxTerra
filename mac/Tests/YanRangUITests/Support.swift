import XCTest
@testable import YanRangUI

/*
 * [INPUT]: 依赖 XCTest；读仓库里 tests/contract 的样例
 * [OUTPUT]: 对外提供 TempDirCase(临时目录、假子进程、假引擎状态)、MemoryDefaults、eventually、contract
 * [POS]: YanRangUITests 的公共底座：每个用例一个临时目录，绝不读写真实日志与偏好
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
let repo = URL(fileURLWithPath: #filePath)
    .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()

/// 界面与 Python 共用的样例。
func contract(_ name: String) throws -> Any {
    try JSONSerialization.jsonObject(with: Data(contentsOf: repo.appendingPathComponent("tests/contract/\(name)")))
}

func contractObject(_ name: String) throws -> [String: Any] { try XCTUnwrap(contract(name) as? [String: Any]) }

class TempDirCase: XCTestCase {
    private(set) var dir: URL!

    override func setUpWithError() throws {
        dir = FileManager.default.temporaryDirectory.resolvingSymlinksInPath().appendingPathComponent("yanrang-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws { try FileManager.default.removeItem(at: dir) }

    @discardableResult
    func write(_ text: String, to path: String) throws -> URL {
        let file = dir.appendingPathComponent(path)
        try FileManager.default.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true)
        try text.write(to: file, atomically: true, encoding: .utf8)
        return file
    }

    func write(json: Any, to path: String) throws {
        try write(String(decoding: JSONSerialization.data(withJSONObject: json), as: UTF8.self), to: path)
    }

    func text(_ path: String) -> String { (try? String(contentsOf: dir.appendingPathComponent(path), encoding: .utf8)) ?? "" }

    func exists(_ path: String) -> Bool { FileManager.default.fileExists(atPath: dir.appendingPathComponent(path).path) }

    /// 一个假的子进程：脚本里可用 $DIR 指代这个用例的临时目录。
    func script(_ body: String, named name: String = "fake.sh") throws -> String {
        let file = try write("#!/bin/bash\nDIR='\(dir.path)'\n\(body)\n", to: name)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: file.path)
        return file.path
    }

    /// 写一份引擎状态：以共用样例为底，改掉几处。heartbeat 不指定时就是此刻。
    func publish(_ changes: [String: Any] = [:]) throws {
        var state = try contractObject("state.json")
        state["heartbeat"] = Date().timeIntervalSince1970
        state["vault"] = dir.appendingPathComponent("vault").path
        state["issue"] = ["code": "", "detail": ""]
        for (key, value) in changes {
            if let part = value as? [String: Any], let whole = state[key] as? [String: Any] {
                state[key] = whole.merging(part) { $1 }
            } else {
                state[key] = value
            }
        }
        try write(json: state, to: "state.json")
    }

    /// 界面发出的命令，按引擎取走的顺序。
    func commands() throws -> [[String: Any]] {
        let folder = dir.appendingPathComponent("commands")
        return try FileManager.default.contentsOfDirectory(atPath: folder.path).sorted().map {
            try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: folder.appendingPathComponent($0))) as? [String: Any])
        }
    }
}

/// 等一件事发生，发生了立刻往下走；等不到就算失败。上限放宽，机器忙时不误报。
@MainActor
func eventually(_ what: String, within seconds: Double = 30, file: StaticString = #filePath, line: UInt = #line,
                _ happened: () throws -> Bool) async rethrows {
    let deadline = Date().addingTimeInterval(seconds)
    while try !happened() {
        if Date() > deadline { return XCTFail("等了 \(seconds) 秒仍没有：\(what)", file: file, line: line) }
        try? await Task.sleep(for: .milliseconds(20))
    }
}

/// 只在内存里的偏好设置，不在系统里留下文件。
final class MemoryDefaults: UserDefaults {
    private var values: [String: Any] = [:]
    private let lock = NSLock()

    override func object(forKey key: String) -> Any? { lock.withLock { values[key] } }
    override func set(_ value: Any?, forKey key: String) { lock.withLock { values[key] = value } }
    override func set(_ value: Bool, forKey key: String) { set(value as Any?, forKey: key) }
    override func string(forKey key: String) -> String? { object(forKey: key) as? String }
    override func bool(forKey key: String) -> Bool { object(forKey: key) as? Bool ?? false }
    override func array(forKey key: String) -> [Any]? { object(forKey: key) as? [Any] }
    override func stringArray(forKey key: String) -> [String]? { object(forKey: key) as? [String] }
}
