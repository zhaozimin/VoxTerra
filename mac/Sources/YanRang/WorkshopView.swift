import SwiftUI
import UniformTypeIdentifiers

/*
 * [INPUT]: 依赖 WorkshopEngine(@EnvironmentObject)、Engine(@EnvironmentObject)、card()/clickable()、Color 令牌
 * [OUTPUT]: 对外提供 WorkshopView（离线工坊：拖入/选文件、U 盘绑定自动导入、实时进度、3 秒切片试听命名与单文件融合状态）
 * [POS]: mac/YanRang 的离线批处理主页面；睡前插盘自动跑、早起听 3 秒给 A/B/C 命名并记住声纹
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

private func fmtDuration(_ sec: Double) -> String {
    let s = max(0, Int(sec.rounded()))
    let h = s / 3600
    let m = (s % 3600) / 60
    let r = s % 60
    if h > 0 { return "\(h)h \(m)m" }
    if m > 0 { return "\(m)m \(r)s" }
    return "\(r)s"
}

private func stageLabel(_ stage: String) -> String {
    switch stage {
    case "starting":   return "启动中"
    case "models":     return "校验模型"
    case "diarize":    return "去空白与声纹切分"
    case "cluster":    return "熟人匹配与聚类"
    case "clips":      return "提取 3 秒切片"
    case "transcribe": return "本地语音转写"
    case "merge":      return "锚点校时与融合"
    case "done":       return "已完成"
    case "error":      return "出错"
    default:           return stage.isEmpty ? "待命" : stage
    }
}

struct WorkshopView: View {
    @EnvironmentObject var engine: Engine
    @EnvironmentObject var workshop: WorkshopEngine
    @Binding var page: Page
    @State private var isDropTargeted = false

    var body: some View {
        ScrollView {
            VStack(spacing: 14) {
                headerAndDropZone
                usbBindingCard
                if workshop.isRunning || !workshop.lastError.isEmpty || !workshop.noticeBanner.isEmpty {
                    statusBannerCard
                }
                sessionSection
            }
            .padding(.horizontal, 20).padding(.bottom, 20).padding(.top, 4)
        }
        .background(Color.appBg)
        .onAppear {
            workshop.attachVault(engine.vault)
            workshop.refreshMountedVolumes()
            workshop.checkModelsReady()
            workshop.reloadSessions()
        }
        .onChange(of: engine.vault) { _, v in workshop.attachVault(v) }
    }

    // ── 1. 顶部拖拽与一键导入英雄区 ──
    private var headerAndDropZone: some View {
        HStack(spacing: 16) {
            VStack(alignment: .leading, spacing: 7) {
                HStack(spacing: 8) {
                    Text("离线工坊")
                        .font(.system(size: 25, weight: .bold))
                    Text("全本地 · ¥0 API")
                        .font(.system(size: 12.5, weight: .semibold))
                        .padding(.horizontal, 9).padding(.vertical, 3)
                        .background(Capsule().fill(Color.ok.opacity(0.14)))
                        .foregroundStyle(Color.ok)
                    Text(workshop.modelsReady ? "Pyannote + CAM++ 就绪" : "首次运行将自动下模型(~30MB)")
                        .font(.system(size: 12.5, weight: .medium))
                        .padding(.horizontal, 9).padding(.vertical, 3)
                        .background(Capsule().fill(Color.sunken))
                        .foregroundStyle(Color.textSecondary)
                    Button { page = .settings } label: {
                        Text("识别模型：\(workshop.activeAsrDisplayName)")
                            .font(.system(size: 12.5, weight: .medium))
                            .padding(.horizontal, 9).padding(.vertical, 3)
                            .background(Capsule().fill(Color.info.opacity(0.14)))
                            .foregroundStyle(Color.info)
                    }
                    .buttonStyle(.plain)
                    .clickable()
                }
                Text("拖入 16–20h MP3/MP4 或睡前插 U 盘：自动删空白、辨认「我 / 熟人 / A·B·C」、用白天实时日志锚定北京时间并合并进工作日志，润色交给次日早 8 点 Gemini 报告。")
                    .font(.system(size: 14.5))
                    .foregroundStyle(Color.textSecondary)
                    .fixedSize(horizontal: false, vertical: true)

                HStack(spacing: 18) {
                    Toggle("用白天实时日志锁死北京时间", isOn: $workshop.useLiveAnchor)
                        .toggleStyle(.checkbox).font(.system(size: 13.5))
                    Toggle("转完删手动拖入原件（U 盘缓冲副本始终自动清理）", isOn: $workshop.deleteSourceAfterCommit)
                        .toggleStyle(.checkbox).font(.system(size: 13.5))
                }
                .padding(.top, 4)
            }
            Spacer(minLength: 12)
            VStack(spacing: 8) {
                Button { workshop.pickFilesAndRun() } label: {
                    Label("导入 MP3 / MP4 开始", systemImage: "waveform.badge.plus")
                        .font(.system(size: 14, weight: .medium))
                        .frame(minWidth: 176)
                }
                .controlSize(.large)
                .buttonStyle(.borderedProminent)
                .tint(Color.brand)
                .disabled(workshop.isRunning)
                .clickable()

                Text("也可直接把录音文件拖进此卡片")
                    .font(.system(size: 12.5))
                    .foregroundStyle(Color.textTertiary)
            }
        }
        .padding(16)
        .card()
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .stroke(isDropTargeted ? Color.brand : .clear, style: StrokeStyle(lineWidth: 2, dash: [6, 4]))
        )
        .onDrop(of: [.fileURL], isTargeted: $isDropTargeted) { providers in
            var urls: [URL] = []
            let group = DispatchGroup()
            for p in providers {
                group.enter()
                _ = p.loadObject(ofClass: URL.self) { url, _ in
                    if let url { urls.append(url) }
                    group.leave()
                }
            }
            group.notify(queue: .main) { workshop.handleDroppedURLs(urls) }
            return true
        }
    }

    // ── 2. 睡前插 U 盘自动导入条 ──
    private var usbBindingCard: some View {
        HStack(spacing: 12) {
            Image(systemName: "externaldrive.badge.checkmark")
                .font(.system(size: 20))
                .foregroundStyle(Color.brand)
            VStack(alignment: .leading, spacing: 3) {
                Text("睡前 U 盘即插即导")
                    .font(.system(size: 15.5, weight: .semibold))
                Text("绑定录音笔卷名后，插盘自动高速拷到本地缓冲并开跑，1 分钟即可拔盘充电。")
                    .font(.system(size: 13.5)).foregroundStyle(Color.textSecondary)
            }
            Spacer(minLength: 8)
            Menu {
                if workshop.mountedVolumes.isEmpty {
                    Text("当前未检测到外接 U 盘 / 录音笔")
                } else {
                    ForEach(workshop.mountedVolumes, id: \.self) { vol in
                        Button(vol) { workshop.boundVolumeName = vol }
                    }
                }
                Divider()
                Button("清除绑定") { workshop.boundVolumeName = "" }
            } label: {
                HStack(spacing: 6) {
                    Text(workshop.boundVolumeName.isEmpty ? "选择已插 U 盘…" : "已绑：\(workshop.boundVolumeName)")
                        .font(.system(size: 13.5, weight: .medium))
                        .foregroundStyle(Color.appFg)
                        .lineLimit(1)
                    Image(systemName: "chevron.up.chevron.down")
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(Color.textTertiary)
                }
                .padding(.horizontal, 12).padding(.vertical, 6)
                .background(RoundedRectangle(cornerRadius: 7).fill(Color.sunken))
                .overlay(RoundedRectangle(cornerRadius: 7).stroke(Color.hairline, lineWidth: 1))
                .contentShape(Rectangle())
            }
            .menuStyle(.button)
            .buttonStyle(.plain)
            .menuIndicator(.hidden)
            .fixedSize()
            .clickable()

            Toggle("插盘自动跑", isOn: $workshop.autoImportUSB)
                .toggleStyle(.switch)
                .controlSize(.small)
                .font(.system(size: 13.5))

            Button("立即扫描") { workshop.scanBoundVolumeNow() }
                .controlSize(.regular)
                .disabled(workshop.boundVolumeName.isEmpty || workshop.isRunning)
                .clickable()
        }
        .padding(.horizontal, 16).padding(.vertical, 12)
        .card()
    }

    // ── 3. 运行进度 / 通知 / 错误条 ──
    private var statusBannerCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            if workshop.isRunning {
                HStack {
                    ProgressView().controlSize(.small)
                    Text(stageLabel(workshop.stage))
                        .font(.system(size: 14.5, weight: .semibold))
                    Text(workshop.detail)
                        .font(.system(size: 14))
                        .foregroundStyle(Color.textSecondary)
                    Spacer()
                    Text("\(Int(workshop.progress * 100))%")
                        .font(.system(size: 13.5, design: .monospaced))
                        .foregroundStyle(Color.brand)
                    Button("中止") { workshop.cancelBatchRun() }
                        .controlSize(.regular)
                        .clickable()
                }
                ProgressView(value: workshop.progress)
                    .tint(Color.brand)
            }
            if !workshop.lastError.isEmpty {
                HStack(spacing: 8) {
                    Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(Color.danger)
                    Text(workshop.lastError).font(.system(size: 14)).foregroundStyle(Color.danger)
                    Spacer()
                    Button("关闭") { workshop.lastError = "" }.buttonStyle(.plain).font(.system(size: 13))
                }
            }
            if !workshop.noticeBanner.isEmpty {
                HStack(spacing: 8) {
                    Image(systemName: "checkmark.circle.fill").foregroundStyle(Color.ok)
                    Text(workshop.noticeBanner).font(.system(size: 14)).foregroundStyle(Color.appFg)
                    Spacer()
                    Button("关闭") { workshop.noticeBanner = "" }.buttonStyle(.plain).font(.system(size: 13))
                }
            }
        }
        .padding(14)
        .card()
    }

    // ── 4. 说话人试听命名工作台 ──
    @ViewBuilder
    private var sessionSection: some View {
        if let s = workshop.currentSession {
            VStack(alignment: .leading, spacing: 14) {
                // 日期切换条 + 打开工作日志
                HStack(spacing: 8) {
                    Text("已处理批次").font(.system(size: 16, weight: .semibold))
                    ScrollView(.horizontal, showsIndicators: false) {
                        HStack(spacing: 6) {
                            ForEach(workshop.sessions) { item in
                                let active = item.dateKey == s.dateKey
                                Button(item.dateKey) { workshop.selectedDateKey = item.dateKey }
                                    .buttonStyle(.plain)
                                    .font(.system(size: 13.5, weight: active ? .semibold : .regular, design: .monospaced))
                                    .padding(.horizontal, 11).padding(.vertical, 5)
                                    .background(RoundedRectangle(cornerRadius: 7).fill(active ? Color.brand : Color.sunken))
                                    .foregroundStyle(active ? .white : Color.appFg)
                                    .clickable()
                            }
                        }
                    }
                    Spacer()
                    Button { workshop.openDayNote(s.dateKey) } label: {
                        Label("打开 \(s.dateKey).md", systemImage: "doc.text")
                    }
                    .controlSize(.regular)
                    .clickable()
                }

                // 统计与校时状态卡
                HStack(spacing: 12) {
                    miniStat("原始时长", fmtDuration(s.rawDurationSec), "有效人声 \(fmtDuration(s.speechDurationSec))")
                    miniStat("重叠智能去重", "\(s.overlapMerged) 句", "保独有实时 \(s.liveOnlyKept) 句")
                    miniStat("新增他人发言", "\(s.offlineOtherAdded) 句", "合并后总计 \(s.totalRendered) 行")
                    VStack(alignment: .leading, spacing: 4) {
                        HStack(spacing: 5) {
                            Image(systemName: s.anchorLocked ? "clock.badge.checkmark" : "clock")
                                .foregroundStyle(s.anchorLocked ? Color.ok : Color.info)
                            Text(s.anchorLocked ? "实时锚点已锁死北京时间" : "元数据推算北京时间")
                                .font(.system(size: 14, weight: .semibold))
                        }
                        Text(s.anchorReason.isEmpty ? (s.sourceDeleted ? "原始大音频已按 D4 自动清理" : "就绪") : s.anchorReason)
                            .font(.system(size: 13)).foregroundStyle(Color.textSecondary)
                            .lineLimit(2)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(12)
                    .background(RoundedRectangle(cornerRadius: 8).fill(Color.sunken))
                }

                // 说话人卡片列表
                VStack(spacing: 10) {
                    ForEach(s.speakers) { sp in
                        SpeakerWorkbenchRow(dateKey: s.dateKey, speaker: sp)
                    }
                }
            }
            .padding(16)
            .card()
        } else {
            // 空态：清晰三步指引
            VStack(spacing: 14) {
                Image(systemName: "waveform.and.person.filled")
                    .font(.system(size: 36))
                    .foregroundStyle(Color.brand)
                Text("还没有离线批处理记录")
                    .font(.system(size: 18, weight: .semibold))
                Text("① 点右上角「导入 MP3 / MP4 开始」或绑定录音 U 盘 → ② 纯本地自动去空白、区分「我 / 熟人 / A·B·C」并合并到工作日志 → ③ 早起在这里听 3 秒切片输入姓名记住声纹。")
                    .font(.system(size: 14.5))
                    .foregroundStyle(Color.textSecondary)
                    .multilineTextAlignment(.center)
                    .frame(maxWidth: 660)
            }
            .frame(maxWidth: .infinity)
            .padding(.vertical, 36)
            .padding(.horizontal, 20)
            .card()
        }
    }

    private func miniStat(_ title: String, _ val: String, _ sub: String) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(title).font(.system(size: 13)).foregroundStyle(Color.textTertiary)
            Text(val).font(.system(size: 20, weight: .semibold)).monospacedDigit()
            Text(sub).font(.system(size: 12.5)).foregroundStyle(Color.textSecondary)
        }
        .frame(minWidth: 128, alignment: .leading)
        .padding(12)
        .background(RoundedRectangle(cornerRadius: 8).fill(Color.sunken))
    }
}

private struct SpeakerWorkbenchRow: View {
    @EnvironmentObject var workshop: WorkshopEngine
    let dateKey: String
    let speaker: BatchSpeakerCard
    @State private var draftName = ""

    private var dotColor: Color {
        if speaker.isSelf { return Color.brand }
        if speaker.id.hasPrefix("contact:") { return Color.info }
        if speaker.id.hasPrefix("cluster:") { return Color.warn }
        return Color.textTertiary
    }

    private var roleBadge: String {
        if speaker.isSelf { return "机主" }
        if speaker.id.hasPrefix("contact:") { return "熟人库命中" }
        if speaker.id.hasPrefix("cluster:") { return "待备注" }
        return "环境人声"
    }

    var body: some View {
        HStack(spacing: 14) {
            // 左：头像点 + 名字 + 统计
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 7) {
                    Circle().fill(dotColor).frame(width: 9, height: 9)
                    Text(speaker.label)
                        .font(.system(size: 16, weight: .semibold))
                        .strikethrough(speaker.hidden)
                    Text(roleBadge)
                        .font(.system(size: 12, weight: .medium))
                        .padding(.horizontal, 7).padding(.vertical, 2)
                        .background(Capsule().fill(dotColor.opacity(0.14)))
                        .foregroundStyle(dotColor)
                }
                Text("\(speaker.turnCount) 句 · \(fmtDuration(speaker.durationSec))")
                    .font(.system(size: 13)).foregroundStyle(Color.textTertiary)
            }
            .frame(minWidth: 170, alignment: .leading)

            // 中：3 秒代表切片试听按钮
            HStack(spacing: 6) {
                if speaker.clips.isEmpty {
                    Text("无试听切片").font(.system(size: 13)).foregroundStyle(Color.textTertiary)
                } else {
                    ForEach(speaker.clips) { clip in
                        let playing = workshop.playingClipPath == clip.clipPath
                        Button { workshop.togglePlayClip(clip.clipPath) } label: {
                            HStack(spacing: 4) {
                                Image(systemName: playing ? "stop.fill" : "play.fill")
                                    .font(.system(size: 11))
                                Text(String(format: "%.1fs", clip.duration))
                                    .font(.system(size: 12.5, design: .monospaced))
                            }
                            .padding(.horizontal, 10).padding(.vertical, 5)
                            .background(Capsule().fill(playing ? Color.brand : Color.sunken))
                            .foregroundStyle(playing ? .white : Color.appFg)
                        }
                        .buttonStyle(.plain)
                        .clickable()
                    }
                }
            }

            Spacer(minLength: 8)

            // 右：输入姓名并记住声纹 / 隐藏路人
            if !speaker.isSelf && speaker.id != "ambient" {
                HStack(spacing: 6) {
                    TextField("输入姓名，如：老王", text: $draftName)
                        .textFieldStyle(.roundedBorder)
                        .frame(width: 145)
                        .onSubmit { submitRename() }
                    Button("命名并记住") { submitRename() }
                        .buttonStyle(.borderedProminent)
                        .tint(Color.brand)
                        .controlSize(.regular)
                        .disabled(draftName.trimmingCharacters(in: .whitespaces).isEmpty)
                        .clickable()
                    Button("这是我") {
                        workshop.renameSpeaker(dateKey: dateKey, fromID: speaker.id, toName: "我", asSelf: true)
                    }
                    .controlSize(.regular)
                    .clickable()
                    Button(speaker.hidden ? "恢复" : "标路人隐藏") {
                        workshop.toggleHideSpeaker(dateKey: dateKey, speakerID: speaker.id, currentlyHidden: speaker.hidden)
                    }
                    .controlSize(.regular)
                    .clickable()
                }
            } else if speaker.id == "ambient" {
                Button(speaker.hidden ? "恢复显示" : "隐藏环境人声") {
                    workshop.toggleHideSpeaker(dateKey: dateKey, speakerID: speaker.id, currentlyHidden: speaker.hidden)
                }
                .controlSize(.regular)
                .clickable()
            } else {
                Text("已合并至当日工作日志")
                    .font(.system(size: 13.5))
                    .foregroundStyle(Color.ok)
            }
        }
        .padding(.horizontal, 14).padding(.vertical, 11)
        .background(RoundedRectangle(cornerRadius: 9).fill(Color.appBg))
        .overlay(
            RoundedRectangle(cornerRadius: 9)
                .stroke(speaker.id.hasPrefix("cluster:") && !speaker.hidden ? Color.warn.opacity(0.45) : Color.hairline, lineWidth: 1)
        )
        .opacity(speaker.hidden ? 0.55 : 1.0)
    }

    private func submitRename() {
        let name = draftName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty else { return }
        workshop.renameSpeaker(dateKey: dateKey, fromID: speaker.id, toName: name)
        draftName = ""
    }
}
