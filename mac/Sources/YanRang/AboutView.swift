import SwiftUI

/*
 * [INPUT]: 依赖 Engine 的更新检查、appVersion、openLink、Asset.logo、BrandIcon/Brand、Color 令牌
 * [OUTPUT]: 对外提供 AboutView（版本与检查更新 + 产品介绍 + 作者链接，真 logo + 真品牌图标）
 * [POS]: 关于页。言壤只在两处联网，其一就是这里的「检查更新」，由用户点了才查
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

private enum IconKind { case sf(String), brand(String), starMap }

private struct LinkRow: View {
    let kind: IconKind
    let label: String
    let show: String
    let url: String
    @State private var hover = false

    var body: some View {
        Button { openLink(url) } label: {
            HStack(spacing: 12) {
                Group {
                    switch kind {
                    case .sf(let n): Image(systemName: n).font(.system(size: 15))
                    case .brand(let p): BrandIcon(path: p, color: hover ? .brand : .textTertiary)
                    case .starMap: StarMapIcon(color: hover ? .brand : .textTertiary)
                    }
                }
                .foregroundStyle(hover ? Color.brand : Color.textTertiary)
                .frame(width: 19, height: 19)

                Text(label).font(.system(size: 15.5, weight: .medium))
                Spacer()
                Text(show).font(.system(size: 13.5, design: .monospaced)).foregroundStyle(Color.info)
            }
            .padding(.horizontal, 16).padding(.vertical, 11)
            .background(RoundedRectangle(cornerRadius: 10).fill(hover ? Color.sunken : Color.card))
            .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.hairline, lineWidth: 1))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hover = $0 }
        .clickable()
    }
}

struct AboutView: View {
    @EnvironmentObject var engine: Engine

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            // 头部：左 真 logo + 标题，右 版本 + 更新
            HStack(alignment: .center, spacing: 16) {
                Image(nsImage: Asset.logo)
                    .resizable().interpolation(.high)
                    .frame(width: 64, height: 64)
                    .shadow(color: .black.opacity(0.12), radius: 3, y: 1)
                VStack(alignment: .leading, spacing: 4) {
                    Text("言壤").font(.system(size: 32, weight: .bold))
                    Text("本地实时语音日志 · VoiceLog")
                        .font(.system(size: 15)).foregroundStyle(Color.textSecondary)
                }
                Spacer()
                VStack(alignment: .trailing, spacing: 8) {
                    Text(appVersion)
                        .font(.system(size: 13, weight: .medium))
                        .padding(.horizontal, 10).padding(.vertical, 4)
                        .background(Capsule().fill(Color.sunken))
                        .foregroundStyle(Color.textSecondary)
                    updateRow
                }
            }

            // 介绍
            VStack(alignment: .leading, spacing: 7) {
                Text("言壤 在你自己的电脑上实时聆听麦克风，把你说的话记成当天的文字笔记。")
                Bullet("语音只在这台电脑上处理，从不上传")
                Bullet("实时录音转成文字后立即丢弃，不写盘；导入的录音只为每个人留几段 6 秒以内的试听片段")
                Bullet("注册声纹后只记你本人，自动忽略外放视频与旁人")
                Text("笔记按日期自动归档，随时可在「历史」里翻看。")
            }
            .font(.system(size: 15)).foregroundStyle(Color.textSecondary).textSelection(.enabled)
            .padding(.top, 20)

            Divider().padding(.vertical, 18)

            // 作者
            Text("关于作者").font(.system(size: 16, weight: .semibold))
            (Text("作者 ") + Text("赵子民").fontWeight(.semibold).foregroundColor(Color.appFg)
                + Text("（zhaozimin）。更多工具与资料见下方链接："))
                .font(.system(size: 15)).foregroundStyle(Color.textSecondary)
                .padding(.top, 4).padding(.bottom, 12).textSelection(.enabled)

            VStack(spacing: 8) {
                LinkRow(kind: .brand(Brand.zzm), label: "作者主页", show: "zhaozimin.cn", url: "https://zhaozimin.cn")
                LinkRow(kind: .brand(Brand.obsidian), label: "Obsidian 资料库", show: "obsidian.zhaozimin.cn", url: "https://obsidian.zhaozimin.cn")
                LinkRow(kind: .starMap, label: "课程网站", show: "edu.zhaozimin.cn", url: "https://edu.zhaozimin.cn")
                LinkRow(kind: .brand(Brand.github), label: "GitHub", show: "github.com/zhaozimin", url: "https://github.com/zhaozimin")
                LinkRow(kind: .brand(Brand.x), label: "X", show: "@ZiminZhao", url: "https://x.com/ZiminZhao")
            }
            Spacer(minLength: 0)
        }
        .frame(maxWidth: 680, alignment: .leading)
        .padding(.horizontal, 28).padding(.top, 10).padding(.bottom, 20)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .background(Color.appBg)
    }
}

private extension AboutView {
    @ViewBuilder var updateRow: some View {
        switch engine.update {
        case .available(let version):
            Button { openLink("https://github.com/zhaozimin/VoxTerra/releases/latest") } label: {
                Label("更新到 v\(version)", systemImage: "arrow.triangle.2.circlepath")
            }
            .buttonStyle(.borderedProminent).tint(Color.brand).controlSize(.small).clickable()
        case .checking:
            HStack(spacing: 6) {
                ProgressView().controlSize(.mini)
                Text("正在检查…").font(.system(size: 13)).foregroundStyle(Color.textTertiary)
            }
        case .upToDate:
            Label("已是最新版本", systemImage: "checkmark.seal.fill").font(.system(size: 13)).foregroundStyle(Color.ok)
        case .unchecked, .failed:
            HStack(spacing: 8) {
                if engine.update == .failed {
                    Text("没有连上 GitHub").font(.system(size: 13)).foregroundStyle(Color.warn)
                }
                Button("检查更新") { engine.checkUpdate() }.controlSize(.small).clickable()
            }
        }
    }
}

private func Bullet(_ s: String) -> some View {
    HStack(alignment: .firstTextBaseline, spacing: 8) {
        Circle().fill(Color.textTertiary).frame(width: 5, height: 5)
        Text(s)
    }
}

#Preview {
    AboutView().sampled().frame(width: 1000, height: 700)
}
