import SwiftUI

/*
 * [INPUT]: 依赖 Engine(@EnvironmentObject)、BreathingDot/StatTile/ConfigRow、card() 修饰器、Color 令牌
 * [OUTPUT]: 对外提供 HomeView(首页:状态英雄区 + 暂停按钮 + 统计/配置 + 今日实时流(倒序))
 * [POS]: 四标签页之首,1:1 复刻 desktop/src/pages/Home;经 engine 读今日笔记/状态
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

struct HomeView: View {
    @EnvironmentObject var engine: Engine
    @EnvironmentObject var workshop: WorkshopEngine

    private var activeModelReady: Bool {
        workshop.activeAsrModelID == "sensevoice" ? workshop.sensevoiceReady : engine.modelReady
    }
    private var voiceReady: Bool {
        engine.enrolled || workshop.contacts.contains(where: { $0.role == "self" && $0.sample_count > 0 })
    }

    var body: some View {
        VStack(spacing: 14) {
            // 状态英雄区
            HStack(spacing: 14) {
                BreathingDot(active: engine.listening, muted: engine.muted)
                VStack(alignment: .leading, spacing: 4) {
                    Text(engine.muted ? "已暂停" : engine.listening ? "正在聆听" : "准备中")
                        .font(.system(size: 28, weight: .bold))
                    Text(engine.muted ? "已暂停记录，点右侧按钮继续。" : "在后台把你说的话记成今天的笔记。")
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

            // 统计 + 基础配置状态
            HStack(spacing: 12) {
                // 两个统计块共占左半 → 配置卡占右半 = 1:1:2(对齐 Tauri flex-1/flex-1/flex-[2])
                HStack(spacing: 12) {
                    StatTile(value: "\(engine.count)", label: "今日已记", accent: true)
                    StatTile(value: "\(engine.dropped)", label: "今日滤除", accent: false)
                }
                .frame(maxWidth: .infinity)
                VStack(alignment: .leading, spacing: 9) {
                    ConfigRow(ok: activeModelReady, label: "本地模型",
                              detail: activeModelReady ? "已就绪 · \(workshop.activeAsrDisplayName)" : "未下载（必需）")
                    ConfigRow(ok: voiceReady, label: "声纹",
                              detail: voiceReady
                                ? (engine.speakerOn ? "已注册 · 声纹门开" : "已注册 · 声纹门关")
                                : "未注册（前往「声纹名录」注册）")
                    ConfigRow(ok: !engine.vault.isEmpty, label: "保存位置",
                              detail: engine.vault.isEmpty ? "未设置" : engine.vault)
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
                        Text("今天还没有记录。正常说话，文字会实时出现在这里。")
                            .font(.system(size: 15.5)).foregroundStyle(Color.textTertiary)
                            .frame(maxWidth: .infinity).padding(.vertical, 48)
                    } else {
                        LazyVStack(spacing: 0) {
                            // 倒序显示：最新说的排最顶(仅展示层翻转；Markdown 仍按时间正序 append)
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
}

#Preview {
    @Previewable @StateObject var engine = Engine()
    @Previewable @StateObject var workshop = WorkshopEngine()
    HomeView()
        .environmentObject(engine)
        .environmentObject(workshop)
        .frame(width: 1000, height: 700)
}
