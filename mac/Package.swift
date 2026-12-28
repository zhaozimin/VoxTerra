// swift-tools-version:5.9
/*
 * [INPUT]: 依赖 SwiftPM 5.9 以上、macOS 14 SDK；源码在 Sources/，测试在 Tests/
 * [OUTPUT]: 库 YanRangUI(全部界面代码)、可执行文件 YanRang(一句入口)、测试 YanRangUITests
 * [POS]: 界面的编译清单，packaging/macos/common.sh 与 Xcode 都从这里编译
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
import PackageDescription

let package = Package(
    name: "YanRang",
    platforms: [.macOS(.v14)],
    // Xcode 不能预览可执行 target 里的界面，所以界面代码单独成库；可执行文件直接静态链接这些代码，不依赖这个动态库
    products: [
        .library(name: "YanRangUI", type: .dynamic, targets: ["YanRangUI"])
    ],
    targets: [
        .target(
            name: "YanRangUI",
            path: "Sources/YanRang",
            // 图片由 packaging/macos/common.sh 平铺进 Contents/Resources，运行时经 Bundle.main 读取。
            // SwiftPM 生成的 Bundle.module 在自己组装的 .app 里找不到资源包，会直接结束进程
            exclude: ["Resources"]
        ),
        .executableTarget(
            name: "YanRang",
            dependencies: ["YanRangUI"],
            path: "Sources/YanRangApp"
        ),
        .testTarget(
            name: "YanRangUITests",
            dependencies: ["YanRangUI"],
            path: "Tests/YanRangUITests"
        )
    ]
)
