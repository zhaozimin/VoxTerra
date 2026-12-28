# .github/
> L2 | 父级: ../CLAUDE.md

GitHub 上的自动流程。macOS 成品不在这里构建：签名证书只在作者本机，见 `packaging/`。

## 成员清单

### `workflows/`
- `check.yml`: 仓库的门禁。代码检查、Python 测试、界面测试，推送到 main 与每个合并请求都跑。
- `build-windows.yml`: 构建 Windows 安装包。打 `vX.Y-win` 标签时挂到 Release。
- `build-windows-offline.yml`: 构建自带模型的 Windows 安装包，只能手动触发。

[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
