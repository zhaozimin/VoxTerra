import SwiftUI

/*
 * [INPUT]: 依赖 WorkshopEngine(@EnvironmentObject)的 cancelMicEnroll、Enrollment、Color 令牌
 * [OUTPUT]: 对外提供 MicEnrollOverlay
 * [POS]: 登记声纹时盖在整个窗口上的朗读浮层，由 RootView 摆放：稿子、音量、进度，随时可取消
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

// 朗读稿：说明与「再读一遍」的提示都写在正文里，读出来就是引导，稿子下方不再另设提示。
private let kEnrollScript =
    "你好，我正在为这台设备注册我的声音。从现在起，它只会记录我本人说的话，" +
    "自动忽略身边其他人的交谈和外放的视频声音。请用平时聊天的音量，自然地把这段话读完就好，" +
    "中间停顿一下也没关系。它只采集你的声音，与你读的内容无关。读完了倒计时还没结束，从头再读一遍就行。"

struct MicEnrollOverlay: View {
    @EnvironmentObject var workshop: WorkshopEngine
    let enrollment: Enrollment
    private var isSelf: Bool { enrollment.name == Enrollment.selfName }
    private var progress: Double { min(1, enrollment.voicedSec / enrollment.targetSec) }
    private var heard: Bool { enrollment.level > 0.15 }

    var body: some View {
        ZStack {
            Color.black.opacity(0.45).ignoresSafeArea()
            VStack(spacing: 16) { content }
                .padding(32).frame(width: 470)
                .background(RoundedRectangle(cornerRadius: 16, style: .continuous).fill(Color.card))
                .overlay(RoundedRectangle(cornerRadius: 16, style: .continuous).stroke(Color.hairline, lineWidth: 1))
                .shadow(color: .black.opacity(0.3), radius: 24, y: 8)
        }
    }

    @ViewBuilder private var content: some View {
        HStack(spacing: 8) {
            Image(systemName: "mic.fill").foregroundStyle(Color.brand)
            Text(isSelf ? "录入「我的声音」" : "录入「\(enrollment.name)」的声音")
                .font(.system(size: 18, weight: .semibold))
        }
        Text(isSelf
             ? "请用平时聊天的音量朗读下面的文字，采满 \(Int(enrollment.targetSec)) 秒自动完成。原始录音用完即删，这段话也不会记进日志。"
             : "请让「\(enrollment.name)」用自然的语速说几句话，采满 \(Int(enrollment.targetSec)) 秒就能记住 TA 的声音。")
            .font(.system(size: 14))
            .foregroundStyle(Color.textSecondary)
            .multilineTextAlignment(.center)

        if isSelf {
            Text(kEnrollScript)
                .font(.system(size: 16)).lineSpacing(6)
                .padding(16)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(RoundedRectangle(cornerRadius: 10).fill(Color.sunken))
        }

        VStack(spacing: 8) {
            if !enrollment.saving { levelBar }
            ProgressView(value: progress).tint(Color.brand)
            HStack {
                Text(enrollment.saving ? "正在保存声音特征…"
                     : String(format: "已采到人声 %.1f / %.0f 秒", enrollment.voicedSec, enrollment.targetSec))
                    .font(.system(size: 13.5)).monospacedDigit()
                    .foregroundStyle(enrollment.saving ? Color.brand : Color.textSecondary)
                Spacer()
                if !enrollment.saving {
                    Text("\(Int(progress * 100))%")
                        .font(.system(size: 13, design: .monospaced))
                        .foregroundStyle(Color.textTertiary)
                }
            }
        }

        Button("取消") { workshop.cancelMicEnroll() }
            .controlSize(.large)
            .keyboardShortcut(.cancelAction)
            .disabled(enrollment.saving)
            .clickable()
    }

    // 音量条：开口说话立刻跳动，一眼看出麦克风通没通
    private var levelBar: some View {
        HStack(spacing: 8) {
            Image(systemName: "waveform")
                .font(.system(size: 13))
                .foregroundStyle(heard ? Color.ok : Color.textTertiary)
            GeometryReader { geo in
                ZStack(alignment: .leading) {
                    Capsule().fill(Color.sunken)
                    Capsule()
                        .fill(heard ? Color.ok : Color.textTertiary)
                        .frame(width: max(6, geo.size.width * enrollment.level))
                        .animation(.linear(duration: 0.07), value: enrollment.level)
                }
            }
            .frame(height: 6)
            Text(heard ? "收音中" : "请说话")
                .font(.system(size: 12.5))
                .foregroundStyle(heard ? Color.ok : Color.textTertiary)
                .frame(width: 44, alignment: .trailing)
        }
    }
}

#Preview {
    MicEnrollOverlay(enrollment: Enrollment(name: Enrollment.selfName, targetSec: 20, voicedSec: 7.5, level: 0.6))
        .sampled().frame(width: 1000, height: 700)
}
