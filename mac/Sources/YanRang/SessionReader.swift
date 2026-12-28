import Foundation

/*
 * [INPUT]: 依赖 Foundation；读保存位置里 .meta/ 下离线进程写的 yyyy-MM-dd.session.json
 * [OUTPUT]: 对外提供 SessionReader(读出每天的离线转写概况)及 BatchSessionSummary / BatchSpeakerCard / BatchClipItem
 * [POS]: 离线工坊「已处理批次」的数据来源，由 WorkshopEngine 在后台调用；字段以 tests/contract/session.json 为准
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
struct BatchClipItem: Identifiable, Equatable, Sendable {
    let id: String
    let clipPath: String
    let duration: Double
}

struct BatchSpeakerCard: Identifiable, Equatable, Sendable {
    let id: String              // "me" / "contact:xxxx" / "cluster:A" / "ambient"
    let label: String           // "我" / "老王" / "说话人 A"
    let isSelf: Bool
    let hidden: Bool
    let turnCount: Int
    let durationSec: Double
    let clips: [BatchClipItem]

    /// 我在最前，等着起名的陌生人其次，再是熟人；隐藏的在最后。
    fileprivate var rank: Int {
        if isSelf { return 0 }
        if hidden { return 4 }
        return id.hasPrefix("cluster:") ? 1 : id.hasPrefix("contact:") ? 2 : 3
    }
}

struct BatchSessionSummary: Identifiable, Equatable, Sendable {
    let dateKey: String
    let rawDurationSec: Double
    let speechDurationSec: Double
    let anchorLocked: Bool      // 与实时记录对上了时间
    let anchorReason: String
    let overlapMerged: Int
    let liveOnlyKept: Int
    let offlineOtherAdded: Int
    let totalRendered: Int
    let speakers: [BatchSpeakerCard]
    var id: String { dateKey }
}

actor SessionReader {
    private var cache: [URL: (changed: Date, summary: BatchSessionSummary)] = [:]

    /// 各天的离线转写概况，新的在前。一天的文件可能有几 MB，没变过的不重读。
    func load(vault: URL) -> [BatchSessionSummary] {
        let meta = vault.appendingPathComponent(".meta")
        let files = (try? FileManager.default.contentsOfDirectory(at: meta, includingPropertiesForKeys: [.contentModificationDateKey])) ?? []
        var fresh: [URL: (changed: Date, summary: BatchSessionSummary)] = [:]
        for file in files where file.lastPathComponent.hasSuffix(".session.json") {
            let changed = (try? file.resourceValues(forKeys: [.contentModificationDateKey]))?.contentModificationDate ?? .distantPast
            if let known = cache[file], known.changed == changed {
                fresh[file] = known
            } else if let data = try? Data(contentsOf: file), let s = try? JSONDecoder().decode(SessionFile.self, from: data) {
                fresh[file] = (changed, s.summary(clips: meta.appendingPathComponent("clips")))
            }
        }
        cache = fresh
        return fresh.values.map(\.summary).sorted { $0.dateKey > $1.dateKey }
    }
}

private struct SessionFile: Decodable {
    struct Recording: Decodable {
        struct Anchor: Decodable { let locked: Bool, reason: String }
        let raw_duration_sec: Double, speech_duration_sec: Double
        let anchor_calibration: Anchor
    }
    struct Stats: Decodable { let overlap_merged: Int, live_only_kept: Int, offline_other_added: Int, total_rendered: Int }
    struct Clip: Decodable { let clip_path: String, duration: Double }
    struct Speaker: Decodable {
        let label: String, is_self: Bool, hidden: Bool
        let turn_count: Int, duration_sec: Double, clips: [Clip]
    }
    let date_key: String
    let files: [String: Recording]
    let merge_stats: Stats
    let speakers: [String: Speaker]

    func summary(clips folder: URL) -> BatchSessionSummary {
        let recordings = files.sorted { $0.key < $1.key }.map(\.value)
        let anchor = recordings.first { $0.anchor_calibration.locked } ?? recordings.first
        return BatchSessionSummary(
            dateKey: date_key,
            rawDurationSec: recordings.reduce(0) { $0 + $1.raw_duration_sec },
            speechDurationSec: recordings.reduce(0) { $0 + $1.speech_duration_sec },
            anchorLocked: anchor?.anchor_calibration.locked ?? false,
            anchorReason: anchor?.anchor_calibration.reason ?? "",
            overlapMerged: merge_stats.overlap_merged, liveOnlyKept: merge_stats.live_only_kept,
            offlineOtherAdded: merge_stats.offline_other_added, totalRendered: merge_stats.total_rendered,
            speakers: speakers.map { sid, s in
                BatchSpeakerCard(
                    id: sid, label: s.label, isSelf: s.is_self, hidden: s.hidden,
                    turnCount: s.turn_count, durationSec: s.duration_sec,
                    clips: s.clips.enumerated().compactMap { i, clip in
                        // 切片总在 clips/<批次>/ 里；按这个位置找，笔记文件夹搬过家也听得到
                        let path = folder.appendingPathComponent(clip.clip_path.split(separator: "/").suffix(2).joined(separator: "/")).path
                        return FileManager.default.fileExists(atPath: path)
                            ? BatchClipItem(id: "\(sid)-\(i)", clipPath: path, duration: clip.duration) : nil
                    })
            }.sorted { ($0.rank, -$0.durationSec, $0.id) < ($1.rank, -$1.durationSec, $1.id) })
    }
}
