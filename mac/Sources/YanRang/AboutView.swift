import SwiftUI

/*
 * [INPUT]: 依赖 Engine 的版本策略/热更新/应用内整包更新、appVersion、openLink、Asset.logo、BrandIcon/Brand、Color 令牌
 * [OUTPUT]: 对外提供 AboutView（版本与热补丁标识 + 应用内更新/热更新操作 + 产品介绍 + 作者链接）
 * [POS]: 关于页。承担版本检查、免重装 Python 热补丁与应用内整包升级的唯一操作入口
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

    private var info: UpdateInfo { engine.updateInfo }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            // 头部：左 真 logo + 标题，右 版本/热补丁 + 更新入口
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
                    HStack(spacing: 6) {
                        if !info.patchID.isEmpty {
                            Text("补丁 \(info.patchID)")
                                .font(.system(size: 12, weight: .medium))
                                .padding(.horizontal, 8).padding(.vertical, 4)
                                .background(Capsule().fill(Color.ok.opacity(0.14)))
                                .foregroundStyle(Color.ok)
                        }
                        Text(appVersion)
                            .font(.system(size: 13, weight: .medium))
                            .padding(.horizontal, 10).padding(.vertical, 4)
                            .background(Capsule().fill(Color.sunken))
                            .foregroundStyle(Color.textSecondary)
                    }
                    updateRow
                }
            }

            if showUpdateDetailCard {
                updateDetailCard.padding(.top, 16)
            }

            // 介绍
            VStack(alignment: .leading, spacing: 7) {
                Text("言壤 在你自己的电脑上实时聆听麦克风，把你说的话记成当天的文字笔记。")
                Bullet("语音与文字只在这台电脑上处理，从不上传；联网仅用于下载模型、核对版本安全清单与签名更新包，不携带任何个人数据")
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
    var showUpdateDetailCard: Bool {
        info.isBusy
            || !info.error.isEmpty
            || info.mode == "hot_patch"
            || (info.mode == "optional" && (!info.appNotes.isEmpty || !info.canSelfUpdate))
    }

    @ViewBuilder var updateRow: some View {
        if info.isBusy {
            HStack(spacing: 6) {
                ProgressView().controlSize(.mini)
                Text(stageShortText).font(.system(size: 13)).foregroundStyle(Color.textSecondary)
            }
        } else {
            switch engine.update {
            case .hotPatch(let patchID):
                Button { engine.applyHotPatch() } label: {
                    Label("热更新 \(patchID)", systemImage: "bolt.fill")
                }
                .buttonStyle(.borderedProminent).tint(Color.ok).controlSize(.small).clickable()
            case .available(let version), .forced(let version?):
                if info.canSelfUpdate {
                    Button { engine.applyAppUpdate() } label: {
                        Label("更新到 v\(version)", systemImage: "arrow.triangle.2.circlepath")
                    }
                    .buttonStyle(.borderedProminent).tint(Color.brand).controlSize(.small).clickable()
                } else {
                    Button { openLink(info.releaseURL) } label: {
                        Label("下载 v\(version)", systemImage: "arrow.up.forward.app")
                    }
                    .buttonStyle(.borderedProminent).tint(Color.brand).controlSize(.small).clickable()
                }
            case .forced(nil):
                Button { openLink(info.releaseURL) } label: {
                    Label("前往更新", systemImage: "exclamationmark.triangle.fill")
                }
                .buttonStyle(.borderedProminent).tint(Color.warn).controlSize(.small).clickable()
            case .checking:
                HStack(spacing: 6) {
                    ProgressView().controlSize(.mini)
                    Text("正在检查…").font(.system(size: 13)).foregroundStyle(Color.textTertiary)
                }
            case .upToDate:
                HStack(spacing: 8) {
                    Label("已是最新版本", systemImage: "checkmark.seal.fill").font(.system(size: 13)).foregroundStyle(Color.ok)
                    Button("重查") { engine.checkUpdate() }.controlSize(.mini).clickable()
                }
            case .unchecked, .failed:
                HStack(spacing: 8) {
                    if engine.update == .failed {
                        Text("暂时连不上更新源").font(.system(size: 13)).foregroundStyle(Color.warn)
                    }
                    Button("检查更新") { engine.checkUpdate() }.controlSize(.small).clickable()
                }
            }
        }
    }

    var stageShortText: String {
        switch info.stage {
        case .downloading: "正在下载 \(info.pct)%"
        case .verifying: "正在验签…"
        case .restartingEngine: "正在重载引擎…"
        case .readyToRelaunch: "准备重启…"
        default: ""
        }
    }

    var updateDetailCard: some View {
        VStack(alignment: .leading, spacing: 8) {
            switch info.stage {
            case .downloading:
                HStack {
                    Text(info.mode == "hot_patch" ? "正在下载热补丁 \(info.patchAvailable)…" : "正在下载新版安装包…")
                        .font(.system(size: 13.5, weight: .medium))
                    Spacer()
                    Text("\(info.pct)%").font(.system(size: 12.5, design: .monospaced)).foregroundStyle(Color.textSecondary)
                    Button("取消") { engine.cancelUpdate() }
                        .buttonStyle(.plain).font(.system(size: 12.5)).foregroundStyle(Color.textTertiary).clickable()
                }
                ProgressView(value: Double(info.pct), total: 100)
                    .progressViewStyle(.linear).tint(info.mode == "hot_patch" ? Color.ok : Color.brand)
            case .verifying:
                Text("正在核验签名与完整性，未通过不会改动现有安装…")
                    .font(.system(size: 13)).foregroundStyle(Color.textSecondary)
            case .restartingEngine:
                Text("热补丁验签通过，正在秒级重载语音引擎（界面无需退出）…")
                    .font(.system(size: 13)).foregroundStyle(Color.ok)
            case .readyToRelaunch:
                Text("新版已通过签名与 Apple 公证校验，正在退出并自动替换重启…")
                    .font(.system(size: 13)).foregroundStyle(Color.ok)
            case .idle, .applied, .error:
                if !info.error.isEmpty {
                    HStack(spacing: 10) {
                        Text(info.error).font(.system(size: 13)).foregroundStyle(Color.warn)
                        Spacer()
                        Button("前往下载页") { openLink(info.releaseURL) }
                            .buttonStyle(.plain).font(.system(size: 12.5)).foregroundStyle(Color.info).clickable()
                    }
                } else if info.mode == "hot_patch" {
                    Text("有可用的引擎热补丁（\(info.patchAvailable)）：免重装、秒级生效，签名校验不通过或启动异常会自动回滚。")
                        .font(.system(size: 13)).foregroundStyle(Color.textSecondary)
                    if !info.patchNotes.isEmpty {
                        Text(info.patchNotes).font(.system(size: 12.5)).foregroundStyle(Color.textTertiary)
                    }
                } else if info.mode == "optional" {
                    if !info.appNotes.isEmpty {
                        Text(info.appNotes).font(.system(size: 13)).foregroundStyle(Color.textSecondary)
                    }
                    HStack(spacing: 12) {
                        if !info.canSelfUpdate && !info.selfUpdateNote.isEmpty {
                            Text(info.selfUpdateNote).font(.system(size: 12.5)).foregroundStyle(Color.textTertiary)
                        }
                        Spacer()
                        Button("手动前往 GitHub 下载") { openLink(info.releaseURL) }
                            .buttonStyle(.plain).font(.system(size: 12.5)).foregroundStyle(Color.info).clickable()
                    }
                }
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 10).fill(Color.card))
        .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.hairline, lineWidth: 1))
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
