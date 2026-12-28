import SwiftUI

/*
 * [INPUT]: 依赖 Engine 的模型状态与下载/切换/删除、WorkshopEngine 的分声组件下载、card()、Color 令牌
 * [OUTPUT]: 对外提供 ModelsTab
 * [POS]: 设置页的「模型下载」标签：两张主推卡、离线分声组件、收起来的其余档位。五档模型由引擎统一下载与切换，一次只下一个
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
struct ModelsTab: View {
    @EnvironmentObject var engine: Engine
    @EnvironmentObject var workshop: WorkshopEngine
    @State private var showMoreModels = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            VStack(alignment: .leading, spacing: 4) {
                Text("本地语音模型").font(.system(size: 16, weight: .semibold))
                Text("模型下载后全程在你自己的电脑上离线运行，选一张下载完成即可直接使用。")
                    .font(.system(size: 13.5)).foregroundStyle(Color.textTertiary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 18).padding(.vertical, 13).card()

            if let note = engine.modelNote {
                HStack(spacing: 8) {
                    Image(systemName: "arrow.clockwise.circle")
                    Text(note).fixedSize(horizontal: false, vertical: true)
                }
                .font(.system(size: 13)).foregroundStyle(Color.textSecondary)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 14).padding(.vertical, 9)
                .background(Color.brandSubtle, in: RoundedRectangle(cornerRadius: 8))
            }

            // 双主卡并排：标准推荐(Whisper Turbo) + 轻量快速(SenseVoice)
            HStack(spacing: 12) {
                ForEach(engine.models.filter { !$0.tag.isEmpty }) { FeaturedModelCard(model: $0) }
            }
            .fixedSize(horizontal: false, vertical: true)

            diarizeCard
            moreModels
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
    }

    // 离线多人分声组件（大白话，无技术术语）
    private var diarizeCard: some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 3) {
                Text("离线多人分声组件").font(.system(size: 15.5, weight: .semibold))
                Text("导入录音文件时自动区分不同说话人；首次导入录音也会自动下载。")
                    .font(.system(size: 13)).foregroundStyle(Color.textTertiary)
            }
            Spacer()
            SizeText(text: "≈ 30 MB")
            Group {
                if engine.diarizeReady {
                    ReadyLabel()
                } else if workshop.preparing {
                    ProgressView().controlSize(.small)
                } else {
                    Button { workshop.downloadDiarizeModels() } label: {
                        Label("下载", systemImage: "arrow.down.circle")
                    }
                    .buttonStyle(.bordered).tint(Color.brand).clickable()
                }
            }
            .frame(width: 156, alignment: .trailing)
        }
        .padding(.horizontal, 18).padding(.vertical, 13)
        .card()
    }

    // 其余模型档位折叠收纳（默认收起，减少选择负担）
    private var moreModels: some View {
        VStack(alignment: .leading, spacing: 0) {
            Button {
                withAnimation(.easeInOut(duration: 0.16)) { showMoreModels.toggle() }
            } label: {
                HStack(spacing: 8) {
                    Image(systemName: showMoreModels ? "chevron.down" : "chevron.right")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(Color.textTertiary)
                        .frame(width: 14)
                    Text("更多模型档位（可选）")
                        .font(.system(size: 14.5, weight: .medium))
                        .foregroundStyle(Color.textSecondary)
                    Text("Whisper Small / Base / Tiny")
                        .font(.system(size: 12.5))
                        .foregroundStyle(Color.textTertiary)
                    Spacer()
                }
                .padding(.horizontal, 18).padding(.vertical, 12)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .clickable()

            if showMoreModels {
                Divider()
                VStack(spacing: 0) {
                    ForEach(engine.models.filter { $0.tag.isEmpty }) { ModelRow(model: $0) }
                }
                .padding(.horizontal, 18)
            }
        }
        .card()
    }
}

/// 主推双卡：标准推荐(Whisper Turbo) / 轻量快速(SenseVoice)
private struct FeaturedModelCard: View {
    @EnvironmentObject var engine: Engine
    let model: ModelItem
    private var active: Bool { engine.isUsing(model) }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 6) {
                Text(model.name).font(.system(size: 17, weight: .bold))
                Badge(text: model.tag, color: model.id == "turbo" ? .brand : .info)
                if active { Badge(text: "使用中", color: .ok) }
                Spacer()
                SizeText(text: model.sizeText)
            }
            Text(model.desc)
                .font(.system(size: 13.5))
                .foregroundStyle(Color.textSecondary)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 4)
            HStack {
                Spacer()
                ModelActions(model: model)
            }
        }
        .padding(18)
        .frame(maxWidth: .infinity, alignment: .leading)
        .card()
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .stroke(active ? Color.ok.opacity(0.55) : .clear, lineWidth: 1.5)
        )
    }
}

private struct ModelRow: View {
    @EnvironmentObject var engine: Engine
    let model: ModelItem

    var body: some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 6) {
                    Text(model.name).font(.system(size: 15, weight: .semibold))
                    if engine.isUsing(model) { Badge(text: "使用中", color: .ok) }
                }
                Text(model.desc).font(.system(size: 13)).foregroundStyle(Color.textTertiary)
            }
            Spacer()
            SizeText(text: model.sizeText)
            ModelActions(model: model).frame(width: 156, alignment: .trailing)
        }
        .padding(.vertical, 9)
    }
}

private struct ModelActions: View {
    @EnvironmentObject var engine: Engine
    let model: ModelItem

    var body: some View {
        switch model.state {
        case .notDownloaded:
            Button { engine.downloadModel(model.id) } label: {
                Label("下载", systemImage: "arrow.down.circle")
            }
            .buttonStyle(.borderedProminent).tint(Color.brand).disabled(engine.isDownloading).clickable()
        case .downloading(let done):
            HStack(spacing: 8) {
                ProgressView(value: done).frame(width: 66)
                Text("\(Int((done * 100).rounded()))%").font(.system(size: 13, design: .monospaced))
                    .monospacedDigit().foregroundStyle(Color.textSecondary)
                Button { engine.cancelDownload() } label: { Image(systemName: "xmark.circle.fill") }
                    .buttonStyle(.plain).foregroundStyle(Color.textTertiary).clickable()
                    .help("停止下载（已下部分保留，下次续传）")
            }
        case .downloaded:
            if engine.isUsing(model) {
                ReadyLabel()
            } else {
                HStack(spacing: 8) {
                    Button { engine.useModel(model.id) } label: {
                        Label("使用", systemImage: "checkmark.circle")
                    }
                    .buttonStyle(.bordered).tint(Color.brand).clickable()
                    Button(role: .destructive) { engine.deleteModel(model.id) } label: { Image(systemName: "trash") }
                        .buttonStyle(.bordered).clickable()
                        .help("删除此模型")
                }
            }
        }
    }
}

private struct ReadyLabel: View {
    var body: some View {
        Label("已就绪", systemImage: "checkmark.circle.fill").font(.system(size: 13.5)).foregroundStyle(Color.ok)
    }
}

private struct SizeText: View {
    let text: String
    var body: some View {
        Text(text).font(.system(size: 13, design: .monospaced)).foregroundStyle(Color.textTertiary)
            .frame(minWidth: 78, alignment: .trailing)
    }
}

// 小徽标（推荐/使用中）
private struct Badge: View {
    let text: String, color: Color
    var body: some View {
        Text(text).font(.system(size: 11.5, weight: .semibold))
            .padding(.horizontal, 7).padding(.vertical, 2)
            .background(Capsule().fill(color.opacity(0.14))).foregroundStyle(color)
    }
}

#Preview {
    ModelsTab().sampled().padding(20).frame(width: 1000, height: 700)
}
