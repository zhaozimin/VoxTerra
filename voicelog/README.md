# 从源码运行言壤

这里说明怎样不经安装包、直接用源码运行菜单栏版。日常使用请装 [正式版](../README.md#下载安装)。
代码结构见 [`CLAUDE.md`](CLAUDE.md)。

## 安装

```bash
bash voicelog/install.sh
```

脚本选一个 3.11 以上的 Python（系统自带的 3.9 不行），建虚拟环境 `~/voicelog-venv`，安装依赖，写好开机自启配置。
然后按它最后的提示做两步：手动运行一次并允许使用麦克风，再启用开机自启。

已知的坑：
- Homebrew 的 `python@3.12` 若在建虚拟环境时报 libexpat 错误，改用 [uv](https://docs.astral.sh/uv/)：
  `uv venv --seed --python 3.12 ~/voicelog-venv`，再用它的 pip 安装 `requirements.txt`。
- 声纹门的模型从 HuggingFace 下载。连不上时声纹门放行所有声音，其余功能不受影响。

## 原理

麦克风 → Silero VAD 判断一句话的起止 → 停顿约 0.7 秒算一句结束 → 过时长、响度、声纹三道门 → 本机模型识别 → 清洗与纠错 → 追加进当天笔记。
声音只在内存里，识别完即丢弃。识别以整句为单位，所以文字在说完一两秒后才出现。

## 配置

首次运行时由 `config.example.yaml` 复制出 `voicelog/config.yaml`，每一项都有注释。改完几秒内生效，不必重启。

- `vault_path`：笔记写到哪里，默认在桌面的「言壤语音日志」。接 Obsidian 就填库里的文件夹。
- `model`：`auto` 使用在菜单里下载的模型；也可填本地模型目录或 HuggingFace 仓库名。
- `input_device`：`null` 跟随系统，或编号、名字片段（DJI 接收器叫 `Wireless Mic Rx`）。
- `timezone`：留空跟随系统；填 `Asia/Shanghai` 这类名字则固定不变。
- `replace`：错词 → 正词。英文按整词匹配，`Cloud` 改成 `Claude` 不影响 iCloud。
- `fallback_path`：外置盘断开时先写到这里，接回后自动并回。

## 菜单栏图标

正常时是单色的麦克风图标。需要留意时旁边多一个符号：⏸ 已暂停 · 🟠 外置盘断开，正写到备用文件夹 · ⚠️ 出错，原因见 `voicelog/logs/`。
