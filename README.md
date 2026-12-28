<div align="center">

<img src="docs/logo.png" width="160" alt="言壤 VoiceLog">

# 言壤 · VoiceLog

**本地实时语音日志**

随身麦克风 → 本机实时转写 → Markdown 笔记<br>
<sub>实时的声音不写盘 · 文字不上传 · 识别全在本机 · 零成本</sub>

<br>

[![License](https://img.shields.io/badge/License-MIT-1a1a1a?style=flat-square)](LICENSE)
[![Platform](https://img.shields.io/badge/macOS-Apple%20Silicon-1a1a1a?style=flat-square&logo=apple&logoColor=white)](#下载安装)
[![Release](https://img.shields.io/github/v/release/zhaozimin/VoxTerra?style=flat-square&color=1a1a1a&label=release)](https://github.com/zhaozimin/VoxTerra/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/zhaozimin/VoxTerra/total?style=flat-square&color=1a1a1a&label=downloads)](https://github.com/zhaozimin/VoxTerra/releases)
[![Apple Notarized](https://img.shields.io/badge/Apple-Notarized-1a1a1a?style=flat-square&logo=apple&logoColor=white)](#下载安装)

<br>

[下载安装](#下载安装) · [特性](#特性) · [系统要求](#系统要求) · [配置](#配置) · [隐私](#隐私) · [从源码运行](#从源码运行) · [构建安装包](#构建安装包)

</div>

---

<div align="center">

把一整天随口说的话，自动变成带时间的文字日志，落进你自己的文件夹（可接 Obsidian）。<br>
录音笔里的录音也能导入，按说话人分开，并进同一天的笔记。<br>
全程在本机 Apple 芯片上跑，不烧 API，零成本。

</div>

## 下载安装

<div align="center">

[![下载 macOS](https://img.shields.io/badge/下载_macOS-Apple_Silicon_·_DMG-000000?style=for-the-badge&logo=apple&logoColor=white)](https://github.com/zhaozimin/VoxTerra/releases/latest/download/VoiceLog-macOS.dmg)

<sub>文件名固定，链接永远指向最新版 · [全部发布](https://github.com/zhaozimin/VoxTerra/releases) · [手动下载模型（离线用）](https://github.com/zhaozimin/VoxTerra/releases/tag/models)</sub>

</div>

1. 双击 DMG，把「言壤」拖进「应用程序」。安装包**已通过 Apple 公证**。
2. 打开后允许使用麦克风。
3. 首页会引导两步：选一个存笔记的文件夹，下载一个识别模型。做完就开始记录。

> [!TIP]
> 推荐的 Whisper Turbo 约 1.5 GB，轻量的 SenseVoice 约 160 MB。模型只下载一次，**从 GitHub Release 拉取，不经过 HuggingFace**，之后断网也能用。Whisper 也可以从 [`models`](https://github.com/zhaozimin/VoxTerra/releases/tag/models) 手动下载，解压后把里面的文件夹放进 `~/Library/Application Support/VoiceLog/models/`。

> [!NOTE]
> Windows 版已停止维护，不再提供下载。

## 特性

<table>
<tr>
<td width="50%" valign="top">

#### 全本地 / 零成本
转写跑在本机，不调任何云端 API，断网照跑。

</td>
<td width="50%" valign="top">

#### 隐私优先
实时的声音只在内存里，转完即丢；文字只进你的本地文件夹。详见 [隐私](#隐私)。

</td>
</tr>
<tr>
<td width="50%" valign="top">

#### 整句转写
按「一句话」切分，停顿即落字，日志干净有标点（非逐字流式）。

</td>
<td width="50%" valign="top">

#### 只记你本人
用麦克风朗读 20 秒登记声音，之后自动忽略外放视频与旁人。

</td>
</tr>
<tr>
<td width="50%" valign="top">

#### 离线工坊
导入录音笔、U 盘或本机的录音文件，自动分出每个人说的话，与当天的实时记录对时后合并。给说话人起一次名，以后自动认出。

</td>
<td width="50%" valign="top">

#### 两种识别模型
Whisper 更准，中英混说首选；SenseVoice 更快。在「设置 → 模型下载」里切换。

</td>
</tr>
<tr>
<td width="50%" valign="top">

#### 专名识别增强
把常用的专名写进「设置 → 关键词」，识别时更容易直接写对；还能指定「错词 = 正词」。

</td>
<td width="50%" valign="top">

#### 掉盘不丢字
笔记放在外置盘上、盘断开时，先写进本机的备用文件夹，接回后自动并回当天笔记。

</td>
</tr>
<tr>
<td width="50%" valign="top">

#### 按日期翻看
「历史」页用日历选日，也能搜索全部笔记。

</td>
<td width="50%" valign="top">

#### 后台常驻
菜单栏随时暂停与继续。可设开机自启，也可设启动时不显示窗口。

</td>
</tr>
</table>

## 系统要求

- **Apple 芯片的 Mac**（M 系列），macOS 14 以上
- **一支麦克风**，任何输入设备都行
- 约 2.5 GB 磁盘空间：应用约 1 GB，推荐的识别模型约 1.5 GB

## 配置

日常设置都在应用的「设置」页。完整配置在 `~/Library/Application Support/VoiceLog/config.yaml`，可从「设置 → 配置文件」打开，改完几秒内生效。常用的几项：

| 键 | 作用 |
|:--|:--|
| `vault_path` | 笔记保存在哪个文件夹 |
| `model` | `auto` 使用在应用里下载的模型；也可填本地模型目录 |
| `primary_language` · `secondary_language` | 主要说的语言，以及常夹杂的语言 |
| `timezone` | 时区，决定每句话的时间与归到哪一天。留空跟随系统 |
| `input_device` | 麦克风：`null` 跟随系统，或编号、名字片段 |
| `terms` · `replace` | 关键词，以及「错词 = 正词」 |
| `fallback_path` | 外置盘断开时的备用文件夹 |

全部配置项与说明见 [`voicelog/config.example.yaml`](voicelog/config.example.yaml)。

## 隐私

- **实时录音**：声音只在内存里，转成文字后立即丢弃，不写盘。
- **登记声音**：朗读时录下的声音用完即删，只留下一串代表音色的数字。
- **导入录音**：为每个说话人留几段 6 秒以内的试听片段，方便你认人起名，存在笔记旁的 `.meta/clips/`。
- **文字**：只写进你选的文件夹，不上传。

应用只在两种情况下联网：下载模型，以及你点「检查更新」。声纹门用的模型来自 HuggingFace，其余都来自 GitHub。

> [!IMPORTANT]
> **「夜间整理」是手动配方，不是内置功能。**
> 笔记就是纯 Markdown。你想用云端 Claude 把当天文字整理成日志或推文时，自己打开当天笔记，连同 [`voicelog/claude_prompt.md`](voicelog/claude_prompt.md) 贴给 Claude 即可。这一步**完全由你手动发起**。

## 从源码运行

面向开发者。需要 Python 3.11 以上，推荐 3.12。

```bash
git clone https://github.com/zhaozimin/VoxTerra.git
cd VoxTerra
bash voicelog/install.sh
```

装好的是菜单栏版。脚本最后会提示剩下的两步：允许使用麦克风，启用开机自启。详见 [`voicelog/README.md`](voicelog/README.md)。

SwiftUI 界面用源码里的引擎运行：

```bash
bash mac/bundle.sh
VOICELOG_PYTHON=~/voicelog-venv/bin/python \
VOICELOG_ENGINE="$PWD/voicelog/voicelog_menubar.py" \
  mac/YanRang.app/Contents/MacOS/YanRang
```

改完代码先跑测试，它们不开麦克风，也不碰你的真实数据：

```bash
~/voicelog-venv/bin/python -m unittest discover -s tests
swift test --package-path mac
```

## 构建安装包

```bash
~/voicelog-venv/bin/python -m pip install pyinstaller
bash packaging/macos/build.sh      # 打包、签名、制作 DMG（需要 Developer ID 证书）
bash packaging/macos/notarize.sh   # 公证（需要 Apple ID 的 App 专用密码）
```

没有证书时用 `DEV_ID=- bash packaging/macos/build.sh`，产物只能在本机运行。仓库的结构与模块分工见 [`CLAUDE.md`](CLAUDE.md)。

## License

[MIT](LICENSE) © 2026 zhaozimin

<div align="center">

<br>

<sub>**技术栈** — Apple Silicon · MLX · mlx-whisper · SenseVoice · Silero VAD · SpeechBrain ECAPA · Pyannote 3.0 · CAM++ · Python 3.12 · SwiftUI</sub>

<br>

<sub><a href="https://github.com/zhaozimin/VoxTerra">github.com/zhaozimin/VoxTerra</a> · 言壤 · VoiceLog — 说出来，留下来，留在本地。</sub>

</div>
