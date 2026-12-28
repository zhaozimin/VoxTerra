import Foundation

/*
 * [INPUT]: 依赖 Foundation 的 FileManager 与 UserDefaults
 * [OUTPUT]: 对外提供 RecordingInbox：把录音笔、U 盘里的新录音拷进收件夹，列出还没转写的，挪开转不了的
 * [POS]: 离线工坊的进料口，由 WorkshopEngine 调用。收件夹本身就是待办清单：转写完的由离线进程删掉，还在里面的就是还没转写的，
 *        中途退出、断电、取消都不会漏掉
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
struct RecordingInbox: Sendable {
    static let audioTypes: Set<String> = ["mp3", "mp4", "m4a", "wav", "flac", "aac", "ogg", "mov"]
    private static let spareSpace: Int64 = 2 << 30          // 拷完至少给系统和日志留这么多

    let folder: URL
    private let history: ImportHistory

    init(folder: URL, defaults: UserDefaults = .standard) {
        self.folder = folder
        history = ImportHistory(defaults: defaults)
    }

    var keptFolder: URL { folder.appendingPathComponent("kept") }

    static func isAudio(_ file: URL) -> Bool { audioTypes.contains(file.pathExtension.lowercased()) }

    /// 还没转写的录音。
    var waiting: [URL] { Self.recordings(in: folder) }

    /// 没能完整转成文字、留给用户处理的录音。
    var kept: [URL] { Self.recordings(in: keptFolder) }

    /// 按名字排：录音笔的文件名就是时间顺序。
    private static func recordings(in folder: URL) -> [URL] {
        let files = (try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil, options: .skipsHiddenFiles)) ?? []
        return files.filter(isAudio).sorted { $0.lastPathComponent < $1.lastPathComponent }
    }

    /// 没能完整转成文字的录音挪到 kept/，留给用户处理，不再反复转写。
    func keep(_ file: URL) {
        let fm = FileManager.default
        do {
            try fm.createDirectory(at: keptFolder, withIntermediateDirectories: true)
            try fm.moveItem(at: file, to: Self.vacant(file.lastPathComponent, in: keptFolder))
        } catch {
            NSLog("没能挪走 %@: %@", file.lastPathComponent, error.localizedDescription)
        }
    }

    // ---------------- 从外接盘拷入 ----------------
    struct Haul: Sendable, Equatable {
        var copied = 0
        var problem = ""        // 有录音没拷成的原因；没拷成的下次插盘会再试
    }

    /// 拷入盘里没拷过的录音。每拷完一个就记一个，中途拔盘或退出，下次从断开的地方接着拷。
    func collect(from volume: URL, progress: @Sendable (_ done: Int, _ total: Int) -> Void) -> Haul {
        var haul = Haul()
        do {
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
            removeHalfCopies()
            let fresh = try newRecordings(on: volume)
            for (i, recording) in fresh.enumerated() {
                progress(i, fresh.count)
                do {
                    try take(recording)
                    history.add(recording.signature)
                    haul.copied += 1
                } catch {
                    haul.problem = "\(recording.file.lastPathComponent)：\(error.localizedDescription)"
                }
            }
        } catch {
            haul.problem = error.localizedDescription
        }
        return haul
    }

    private struct Recording {
        let file: URL, size: Int64, changed: Date, created: Date
        var signature: String { "\(file.lastPathComponent)|\(size)|\(Int(changed.timeIntervalSince1970))" }
    }

    private func newRecordings(on volume: URL) throws -> [Recording] {
        let keys: Set<URLResourceKey> = [.isRegularFileKey, .fileSizeKey, .contentModificationDateKey, .creationDateKey]
        var trouble: Error?
        let walk = FileManager.default.enumerator(
            at: volume, includingPropertiesForKeys: Array(keys), options: [.skipsHiddenFiles, .skipsPackageDescendants]
        ) { _, error in
            trouble = trouble ?? error
            return true
        }
        let known = history.all
        var found: [Recording] = []
        for case let file as URL in walk ?? .init() where Self.isAudio(file) {
            guard let v = try? file.resourceValues(forKeys: keys), v.isRegularFile == true, let size = v.fileSize, size > 4096
            else { continue }
            let changed = v.contentModificationDate ?? .distantPast
            let r = Recording(file: file, size: Int64(size), changed: changed, created: v.creationDate ?? changed)
            if !known.contains(r.signature) { found.append(r) }
        }
        if found.isEmpty, let trouble { throw trouble }         // 没有读取权限时也是一个都看不到，不能说成「没有新录音」
        return found.sorted { $0.file.lastPathComponent < $1.file.lastPathComponent }
    }

    /// 先拷成隐藏的半成品，核对大小后再改成正式名字：收件夹里看得见的都是完整的。
    private func take(_ r: Recording) throws {
        let fm = FileManager.default
        let free = try folder.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey]).volumeAvailableCapacityForImportantUsage ?? 0
        guard free - r.size > Self.spareSpace else { throw OfflineWorker.Failure(reason: "电脑磁盘空间不够，腾出空间后再插一次") }
        let half = folder.appendingPathComponent(".\(UUID().uuidString).part")
        do {
            try fm.copyItem(at: r.file, to: half)
            guard (try fm.attributesOfItem(atPath: half.path)[.size] as? Int64) == r.size else {
                throw OfflineWorker.Failure(reason: "没有拷完整")
            }
            // 没有内嵌时间的录音，靠这两个时刻推算是几点录的；从 exFAT 的盘拷来时，系统会把建立时刻换成修改时刻
            try fm.setAttributes([.creationDate: r.created, .modificationDate: r.changed], ofItemAtPath: half.path)
            try fm.moveItem(at: half, to: Self.vacant(r.file.lastPathComponent, in: folder))
        } catch {
            try? fm.removeItem(at: half)
            throw error
        }
    }

    private func removeHalfCopies() {
        let files = (try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)) ?? []
        for f in files where f.pathExtension == "part" { try? FileManager.default.removeItem(at: f) }
    }

    /// 同名文件已经在了，就在名字后面加序号。
    private static func vacant(_ name: String, in folder: URL) -> URL {
        let base = (name as NSString).deletingPathExtension, ext = (name as NSString).pathExtension
        var url = folder.appendingPathComponent(name), n = 2
        while FileManager.default.fileExists(atPath: url.path) {
            url = folder.appendingPathComponent("\(base) \(n).\(ext)")
            n += 1
        }
        return url
    }
}

/// 拷过哪些录音，按先后记最近五千个：用户没清空录音笔时，下次插盘不必重拷。
private struct ImportHistory: @unchecked Sendable {             // UserDefaults 自身可跨线程使用
    private static let key = "yr_usb_imported_v1", limit = 5000
    let defaults: UserDefaults

    private var list: [String] { defaults.stringArray(forKey: Self.key) ?? [] }
    var all: Set<String> { Set(list) }

    func add(_ signature: String) { defaults.set(Array((list + [signature]).suffix(Self.limit)), forKey: Self.key) }
}
