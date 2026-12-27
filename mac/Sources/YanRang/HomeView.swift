import SwiftUI
import AppKit

/*
 * [INPUT]: 依赖 Engine(@EnvironmentObject)、WorkshopEngine(@EnvironmentObject)、BreathingDot/StatTile/ConfigRow、card() 修饰器、Color 令牌
 * [OUTPUT]: 对外提供 HomeView(首页:状态英雄区 + 新手两步引导卡(未就绪时自动呈现) + 统计/配置 + 今日实时流(倒序))
 * [POS]: 六标签页之首；经 engine 读今日笔记/状态，引导首次打开的新用户两步就绪（选目录 → 下模型）
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

struct HomeView: View {
    @EnvironmentObject var engine: Engine
    @EnvironmentObject var workshop: WorkshopEngine
    @Binding var page: Page
    @Binding var settingsTab: SettingsTab

    private var activeModelReady: Bool {
        workshop.activeAsrModelID == "sensevoice"
            ? workshop.sensevoiceReady
            : (engine.modelReady || engine.models.contains(where: { $0.id == workshop.activeAsrModelID && $0.state == .downloaded }))
    }
    private var voiceReady: Bool {
        engine.enrolled || workshop.contacts.contains(where: { $0.role == "self" && $0.sample_count > 0 })
    }
    private var vaultReady: Bool { !engine.vault.isEmpty }
    private var needsOnboarding: Bool { !activeModelReady || !vaultReady }

    var body: some View {
        VStack(spacing: 14) {
            // 状态英雄区
            HStack(spacing: 14) {
                BreathingDot(active: engine.listening, muted: engine.muted)
                VStack(alignment: .leading, spacing: 4) {
                    Text(engine.muted ? "已暂停" : engine.listening ? "正在聆听" : (needsOnboarding ? "准备开始" : "准备中"))
                        .font(.system(size: 28, weight: .bold))
                    Text(
                        needsOnboarding
                            ? "完成下面两步，就可以直接开始记录。"
                            : (engine.muted ? "已暂停记录，点右侧按钮继续。" : "在后台把你说的话记成今天的笔记。")
                    )
                    .font(.system(size: 15.5)).foregroundStyle(Color.textSecondary)
                }
                Spacer()
                Button { engine.toggleMuted() } label: {
                    Label(engine.muted ? "继续录音" : "暂停录音",
                          systemImage: engine.muted ? "play.fill" : "pause.fill")
                        .font(.system(size: 14, weight: .medium))
                        .padding(.horizontal, 2)
                }
                .controlSize(.large)
                .buttonStyle(.borderedProminent)
                .tint(engine.muted ? Color.brand : Color.sunken)
                .foregroundStyle(engine.muted ? .white : Color.appFg)
                .clickable()
            }
            .padding(18)
            .card()

            // 新用户首次使用两步引导：设好保存位置 + 下好语音模型即自动收起，老用户零打扰
            if needsOnboarding {
                HStack(spacing: 14) {
                    onboardingStep(
                        num: "1",
                        title: "设置保存位置",
                        desc: vaultReady ? engine.vault : "选择语音笔记的存放文件夹",
                        done: vaultReady,
                        actionTitle: vaultReady ? "更改" : "选择文件夹…"
                    ) {
                        let panel = NSOpenPanel()
                        panel.canChooseDirectories = true
                        panel.canChooseFiles = false
                        panel.allowsMultipleSelection = false
                        panel.prompt = "选择"
                        if panel.runModal() == .OK, let url = panel.url {
                            engine.setVault(url.path)
                        }
                    }
                    onboardingStep(
                        num: "2",
                        title: "下载语音模型",
                        desc: activeModelReady ? "已就绪 · \(workshop.activeAsrDisplayName)" : "下载到本地后离线转文字，无需联网",
                        done: activeModelReady,
                        actionTitle: activeModelReady ? "切换" : "去下载模型"
                    ) {
                        settingsTab = .models
                        page = .settings
                    }
                }
            }

            // 统计 + 基础配置状态
            HStack(spacing: 12) {
                HStack(spacing: 12) {
                    StatTile(value: "\(engine.count)", label: "今日已记", accent: true)
                    StatTile(value: "\(engine.dropped)", label: "今日滤除", accent: false)
                }
                .frame(maxWidth: .infinity)
                VStack(alignment: .leading, spacing: 9) {
                    ConfigRow(ok: activeModelReady, label: "语音模型",
                              detail: activeModelReady ? "已就绪 · \(workshop.activeAsrDisplayName)" : "未下载（点上方去下载）")
                    ConfigRow(ok: voiceReady, label: "我的声音",
                              detail: voiceReady
                                ? (engine.speakerOn ? "已录入 · 只记本人" : "已录入 · 记录所有人")
                                : "未录入（可选，在「声纹名录」录 20 秒）")
                    ConfigRow(ok: vaultReady, label: "保存位置",
                              detail: vaultReady ? engine.vault : "未设置")
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(16)
                .card()
            }
            .fixedSize(horizontal: false, vertical: true)

            // 今日实时流（保留内部滚动）
            VStack(spacing: 0) {
                HStack {
                    Text("今天的记录").font(.system(size: 17, weight: .semibold))
                    Spacer()
                    Text("\(engine.today.count) 条").font(.system(size: 14)).foregroundStyle(Color.textSecondary)
                }
                .padding(.horizontal, 18).padding(.vertical, 12)
                Divider()
                ScrollView {
                    if engine.today.isEmpty {
                        Text(needsOnboarding ? "完成上方两步后，正常说话就会实时记录在这里。" : "今天还没有记录。正常说话，文字会实时出现在这里。")
                            .font(.system(size: 15.5)).foregroundStyle(Color.textTertiary)
                            .frame(maxWidth: .infinity).padding(.vertical, 48)
                    } else {
                        LazyVStack(spacing: 0) {
                            ForEach(Array(engine.today.reversed())) { line in
                                HStack(alignment: .top, spacing: 12) {
                                    Text(line.time)
                                        .font(.system(size: 14, design: .monospaced))
                                        .foregroundStyle(Color.textTertiary)
                                        .frame(width: 72, alignment: .leading)
                                    Text(line.text).font(.system(size: 16)).textSelection(.enabled)
                                    Spacer(minLength: 0)
                                }
                                .padding(.horizontal, 18).padding(.vertical, 10)
                                Divider().opacity(0.35)
                            }
                        }
                    }
                }
            }
            .card()
            .frame(maxHeight: .infinity)
        }
        .padding(.horizontal, 20).padding(.bottom, 20).padding(.top, 4)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color.appBg)
    }

    private func onboardingStep(
        num: String,
        title: String,
        desc: String,
        done: Bool,
        actionTitle: String,
        action: @escaping () -> Void
    ) -> some View {
        HStack(spacing: 12) {
            ZStack {
                Circle().fill(done ? Color.ok.opacity(0.16) : Color.brandSubtle)
                    .frame(width: 30, height: 30)
                if done {
                    Image(systemName: "checkmark").font(.system(size: 13, weight: .bold)).foregroundStyle(Color.ok)
                } else {
                    Text(num).font(.system(size: 14, weight: .bold)).foregroundStyle(Color.brand)
                }
            }
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.system(size: 15.5, weight: .semibold))
                Text(desc).font(.system(size: 13)).foregroundStyle(Color.textSecondary)
                    .lineLimit(1).truncationMode(.middle)
            }
            Spacer(minLength: 8)
            Button(actionTitle, action: action)
                .buttonStyle(.borderedProminent)
                .tint(done ? Color.sunken : Color.brand)
                .foregroundStyle(done ? Color.appFg : .white)
                .controlSize(.regular)
                .clickable()
        }
        .padding(14)
        .frame(maxWidth: .infinity)
        .card()
    }
}

#Preview {
    @Previewable @StateObject var engine = Engine()
    @Previewable @StateObject var workshop = WorkshopEngine()
    HomeView(page: .constant(.home), settingsTab: .constant(.lang))
        .environmentObject(engine)
        .environmentObject(workshop)
        .frame(width: 1000, height: 700)
}
