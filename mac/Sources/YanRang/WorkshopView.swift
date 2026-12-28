import SwiftUI
import UniformTypeIdentifiers

/*
 * [INPUT]: 依赖 WorkshopEngine(@EnvironmentObject)、Engine(@EnvironmentObject)的当前模型、card()/clickable()、Color 令牌
 * [OUTPUT]: 对外提供 WorkshopView（离线工坊：拖入/选文件、U 盘绑定自动导入、实时进度、3 秒切片试听命名与单文件融合状态）、NoticeBar（结果与错误条）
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
    @Binding var settingsTab: SettingsTab
    @State private var isDropTargeted = false
    @State private var showAdvanced = false

    var body: some View {
        ScrollView {
            VStack(spacing: 14) {
                headerAndDropZone
                advancedOptionsCard
                if workshop.isRunning { progressCard }
                NoticeBar()
                if workshop.leftovers > 0 { leftoverCard }
                sessionSection
            }
            .padding(.horizontal, 20).padding(.bottom, 20).padding(.top, 4)
        }
        .background(Color.appBg)
        .onAppear {
            workshop.refreshMountedVolumes()
            workshop.reloadSessions()
        }
    }

    // ── 1. 顶部拖拽与一键导入区（小白极简：无专业黑话与复杂选项） ──
    private var headerAndDropZone: some View {
        HStack(spacing: 16) {
            VStack(alignment: .leading, spacing: 7) {
                HStack(spacing: 8) {
                    Text("导入录音转文字")
                        .font(.system(size: 25, weight: .bold))
                    Button {
                        settingsTab = .models
                        page = .settings
                    } label: {
                        Text(engine.modelReady ? "当前模型：\(engine.modelLabel)" : "还没有语音模型，去下载")
                            .font(.system(size: 12.5, weight: .medium))
                            .padding(.horizontal, 9).padding(.vertical, 3)
                            .background(Capsule().fill(Color.info.opacity(0.14)))
                            .foregroundStyle(Color.info)
                    }
                    .buttonStyle(.plain)
                    .clickable()
                }
                Text("拖入 MP3、MP4、M4A、WAV 等录音文件，或点右侧按钮选择：自动跳过空白、区分不同说话人，并按时间写入对应日期的文字笔记。")
                    .font(.system(size: 14.5))
                    .foregroundStyle(Color.textSecondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: 12)
            VStack(spacing: 8) {
                Button { workshop.pickFilesAndRun() } label: {
                    Label("选择录音文件", systemImage: "waveform.badge.plus")
                        .font(.system(size: 14.5, weight: .medium))
                        .frame(minWidth: 168)
                }
                .controlSize(.large)
                .buttonStyle(.borderedProminent)
                .tint(Color.brand)
                .clickable()

                Text("也可直接把录音拖到这里")
                    .font(.system(size: 12.5))
                    .foregroundStyle(Color.textTertiary)
            }
        }
        .padding(18)
        .card()
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .stroke(isDropTargeted ? Color.brand : .clear, style: StrokeStyle(lineWidth: 2, dash: [6, 4]))
        )
        .onDrop(of: [.fileURL], isTargeted: $isDropTargeted) { items in
            Task { @MainActor in
                var urls: [URL] = []
                for item in items { if let url = await item.fileURL() { urls.append(url) } }     // 一个一个取，顺序与拖入时一致
                workshop.handleDroppedURLs(urls)
            }
            return true
        }
    }

    // ── 2. U 盘自动导入与进阶设置（默认折叠，保持主界面清爽） ──
    private var advancedOptionsCard: some View {
        VStack(alignment: .leading, spacing: 0) {
            Button {
                withAnimation(.easeInOut(duration: 0.16)) { showAdvanced.toggle() }
            } label: {
                HStack(spacing: 8) {
                    Image(systemName: showAdvanced ? "chevron.down" : "chevron.right")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(Color.textTertiary)
                        .frame(width: 14)
                    Text("进阶设置（U 盘插盘自动导入与校时）")
                        .font(.system(size: 14.5, weight: .medium))
                        .foregroundStyle(Color.textSecondary)
                    if !workshop.boundVolumeName.isEmpty {
                        Text("已绑 U 盘：\(workshop.boundVolumeName)")
                            .font(.system(size: 12, weight: .medium))
                            .padding(.horizontal, 8).padding(.vertical, 2)
                            .background(Capsule().fill(Color.ok.opacity(0.14)))
                            .foregroundStyle(Color.ok)
                    }
                    Spacer()
                }
                .padding(.horizontal, 16).padding(.vertical, 12)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .clickable()

            if showAdvanced {
                Divider()
                VStack(alignment: .leading, spacing: 12) {
                    HStack(spacing: 12) {
                        Image(systemName: "externaldrive.badge.checkmark")
                            .font(.system(size: 18))
                            .foregroundStyle(Color.brand)
                        VStack(alignment: .leading, spacing: 2) {
                            Text("录音笔 / U 盘插盘自动导入")
                                .font(.system(size: 14.5, weight: .semibold))
                            Text("绑定卷名后，插盘自动拷到本机开始转写，盘里的原件不动，转完只清掉本机副本。")
                                .font(.system(size: 13)).foregroundStyle(Color.textSecondary)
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
                            .disabled(workshop.boundVolumeName.isEmpty || workshop.importing)
                            .clickable()
                    }
                    Divider()
                    HStack(spacing: 18) {
                        Toggle("参考当天实时记录自动校准时间", isOn: $workshop.useLiveAnchor)
                            .toggleStyle(.checkbox).font(.system(size: 13.5))
                        Toggle("转完后删除手动导入的原录音文件", isOn: $workshop.deleteSourceAfterCommit)
                            .toggleStyle(.checkbox).font(.system(size: 13.5))
                    }
                }
                .padding(.horizontal, 16).padding(.vertical, 14)
            }
        }
        .card()
    }

    // ── 3. 运行进度 ──
    private var progressCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                ProgressView().controlSize(.small)
                Text(stageLabel(workshop.stage))
                    .font(.system(size: 14.5, weight: .semibold))
                Text(workshop.detail + (workshop.queued > 0 ? "　后面还排着 \(workshop.queued) 批" : ""))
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
        .padding(14)
        .card()
    }

    // 收件夹里没转写完的录音：等模型、被中止、或没能完整转成文字
    private var leftoverCard: some View {
        HStack(spacing: 10) {
            Image(systemName: "tray.full").foregroundStyle(Color.info)
            Text([
                workshop.waiting > 0 ? "从外接盘拷来的录音还有 \(workshop.waiting) 个没转写" : "",
                workshop.kept > 0 ? "有 \(workshop.kept) 个录音没能完整转成文字，原件替你留着" : "",
            ].filter { !$0.isEmpty }.joined(separator: "；")).font(.system(size: 14))
            Spacer()
            if workshop.waiting > 0 {
                Button("继续转写") { workshop.continueInbox() }
                    .disabled(!engine.modelReady || workshop.isRunning).clickable()
            }
            Button("打开所在文件夹") { workshop.revealLeftovers() }.clickable()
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
                        Text(s.anchorReason)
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
                .id(s.dateKey)          // 每天各有各的「说话人 A」：换一天就清掉没提交的姓名
            }
            .padding(16)
            .card()
        } else {
            // 空态：清晰三步指引
            VStack(spacing: 14) {
                Image(systemName: "waveform.and.person.filled")
                    .font(.system(size: 36))
                    .foregroundStyle(Color.brand)
                Text("还没有导入过录音")
                    .font(.system(size: 18, weight: .semibold))
                Text("点右上角「选择录音文件」或直接把音频拖进来，就会自动转成带时间与说话人标签的文字笔记；之后可在这里试听 3 秒片段给说话人备注姓名。")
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
                    Button("这是我") { workshop.claimSpeaker(dateKey: dateKey, fromID: speaker.id) }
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
        .disabled(workshop.editing)
    }

    private func submitRename() {
        let name = draftName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty else { return }
        workshop.renameSpeaker(dateKey: dateKey, fromID: speaker.id, toName: name)
        draftName = ""
    }
}

private extension NSItemProvider {
    func fileURL() async -> URL? {
        await withCheckedContinuation { done in
            _ = loadObject(ofClass: URL.self) { url, _ in done.resume(returning: url) }
        }
    }
}

/// 刚做完的事、和出了什么错。离线工坊与声纹名录共用，各自能关掉。
struct NoticeBar: View {
    @EnvironmentObject var workshop: WorkshopEngine

    var body: some View {
        if !workshop.lastError.isEmpty || !workshop.noticeBanner.isEmpty {
            VStack(alignment: .leading, spacing: 10) {
                if !workshop.lastError.isEmpty {
                    row("exclamationmark.triangle.fill", .danger, workshop.lastError) {
                        (workshop.lastError, workshop.micPermissionDenied) = ("", false)
                    }
                }
                if !workshop.noticeBanner.isEmpty {
                    row("info.circle.fill", .info, workshop.noticeBanner) { workshop.noticeBanner = "" }
                }
            }
            .padding(14)
            .card()
        }
    }

    private func row(_ icon: String, _ color: Color, _ text: String, close: @escaping () -> Void) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Image(systemName: icon).foregroundStyle(color)
            Text(text).font(.system(size: 14)).foregroundStyle(color == .danger ? Color.danger : Color.appFg)
                .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
            Spacer(minLength: 8)
            if color == .danger && workshop.micPermissionDenied {
                Button("打开系统麦克风权限") { openMicrophoneSettings() }
                    .controlSize(.regular).buttonStyle(.borderedProminent).tint(Color.brand).clickable()
            }
            Button("关闭", action: close).buttonStyle(.plain).font(.system(size: 13)).clickable()
        }
    }
}

#Preview {
    WorkshopView(page: .constant(.workshop), settingsTab: .constant(.lang)).sampled().frame(width: 1000, height: 700)
}
