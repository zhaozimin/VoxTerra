# tests/
> L2 | 父级: ../CLAUDE.md

Python 侧与仓库结构的测试，用标准库 unittest。
全部在临时目录里跑：不开麦克风，不加载识别模型，不触网，不读写本机的真实数据。
界面的测试在 `../mac/Tests/`。两种语言对照同一批 `contract/` 样例。

运行全部：`~/voicelog-venv/bin/python -m unittest discover -s tests`

## 成员清单

### 测试
- `test_engine.py`: 实时引擎。切句、暂停与掉线、换麦、识别出错、掉盘补写、设置热更新、模型下载、命令与状态。
- `test_shells.py`: 两种外壳。菜单栏逐个动作走查；无界面引擎以真实子进程验证单实例与收尾退出。
- `test_asr.py`: 识别入口。识别长度的上限，念提示词的识破与复核。
- `test_text_polish.py`: 识别结果的清洗。凭空内容被剪掉，正常内容不受误伤。
- `test_storage.py`: 落盘底座、`config.yaml` 的局部改写与坏文件回退、当天笔记的追加与并回。
- `test_pipeline.py`: 离线主流程与命令行。音频时间轴、损坏文件、断点续跑、删除原录音的条件。
- `test_diarize.py`: 离线转写的纯逻辑。录音时刻、时钟锁定、合并、声纹匹配、跨午夜重算。
- `test_writeback.py`: 写回层。人工改动不丢、删除不复活、断电可恢复，以及随机操作序列下的守恒。
- `test_core.py`: 独立小模块。版本比较、断点续传、更新包校验、三语文案、参数取整。
- `test_hot_update.py`: 热更新与强更版本管理。Ed25519、纯 Python 补丁加载优先级与回滚、规则热更、架构守卫、强更策略与离线缓存、应用内更新预检与闭环。
- `test_repo.py`: 仓库本身。源文件的头部说明、CLAUDE.md 清单与文件一致、脚本兼容 bash 3.2、版本号唯一、机器名不变。

### 共用的场景
- `engine_case.py`: 一个临时数据目录，一台接着假麦克风与假识别模型的引擎。
- `fake_audio.py`: 假听觉。响的块算人声，声音大小就是它的内容。
- `contract_case.py`: 取约定样例，找出实际输出与约定不同的地方。

### `contract/`
- `state.json`: 引擎写给界面的状态。
- `commands.json`: 界面发给引擎的全部命令。
- `params.json`: 七项参数的默认值，两种语言一致。
- `session.json`: 单日会话档案，离线进程写、界面读。
- `worker.json`: 离线进程的进度文件与各子命令的输出。

[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
