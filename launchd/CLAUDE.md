# launchd/
> L2 | 父级: ../CLAUDE.md

从源码运行时的开机自启。成品应用不用它：成品经系统登录项自启，见 `mac/Sources/YanRang/Startup.swift`。

## 成员清单
- `com.six.voicelog.menubar.plist.template`: 自启配置的模板。`voicelog/install.sh` 填入本机路径后写进 `~/Library/LaunchAgents/`。

[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
