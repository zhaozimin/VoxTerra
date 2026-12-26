# docs/
> L2 | 父级: ../CLAUDE.md

README 视觉资产与交付报告域：README hero 素材和人工审计快照在此归档；运行期图标、打包图标仍分别由 `voicelog/assets/` 与 `packaging/macos/` 管理，三域解耦。

## 成员清单
- `logo.png`: README hero logo。3D 写实深色 squircle 应用图标(麦克风+无限符号+绛红线，源自 `packaging/macos/VoiceLog_iconmaster.png`，1024x1024，自带深色背景，亮/暗主题皆稳)。README 顶部以 `<img width="160">` 居中引用。换图只需覆盖此文件，无需动 README。
- `audit-report-2026-07-26.html`: 言壤 v1.2 代码完整性与 24h 可靠性审计快照；汇总静态证据、构建/运行/发布验证、风险优先级和验收门禁，不含语音正文或凭据。
- `plan-offline-diarization-2026-12-26.html`: 言壤 v2.0 离线长音频转写与多说话人声纹分离架构方案；覆盖 say-it 对标勘误、双引擎隔离、六步算法、真实北京时间推断、U 盘通宵闭环与开工前五项拍板决策。

法则: 成员完整·一行一文件·父级链接·视觉资产与审计快照均为可独立打开的交付物，不承载运行时状态。

[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
