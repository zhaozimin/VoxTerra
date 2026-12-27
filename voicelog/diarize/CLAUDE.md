# diarize/
> L2 | 父级: ../CLAUDE.md

言壤 v2.0 离线长音频声纹分离与单文件融合领域包。全部依赖 Apache-2.0/MIT 组件，纯本地离线运行，与实时麦克风管线物理隔离。

## 成员清单
- `__init__.py`: 子包公共导出入口，聚合时间解析、实时锚点校准、重叠融合与声纹库符号。
- `models.py`: 离线声纹模型获取中枢，复用 `model_fetch._fetch_to_part` 断点续传并校验 Pyannote 3.0 分割与达摩院 CAM++ 中文声纹 ONNX 模型。
- `media_time.py`: 四级真实北京时间推断器，按文件名正则、内嵌 PyAV(优先，零外部 ffprobe 依赖) 容器元数据、`birthtime`/`mtime - duration` 交叉验真与异常预警解析录制起始时刻。
- `align_merge.py`: 实时锚点 1D-RANSAC 时钟锁定与重叠区间融合器；用白天 NTP 日志反向校准离线录音笔时钟漂移，并在 `±90s` 窗内执行 1:1 / 1:N / N:1 机主去重与他人完整保留。
- `voiceprint_db.py`: SQLite 本地多样本声纹名录与未知人跨全天凝聚层次聚类(AHC)，按模型空间隔离向量，支持高置信+Margin 熟人锁定、改名入库与时长降序 A/B/C 编号。
- `pipeline.py`: 流式分窗解码(内嵌 PyAV 零外部 ffmpeg 依赖) → Silero VAD 空白压缩映射 → Pyannote 切分 + CAM++ 提取 → 全局聚类与跨麦簇质心复核 → 黄金 3–6s 试听切片(PyAV 精准切片) → SenseVoice/Whisper 批转写、`text_polish` 专名归正与 SQLite 断点续跑。
- `writer.py`: D3 单文件合并落盘与原子重写引擎；以 `.meta/YYYY-MM-DD.session.json` 为真相源幂等渲染 `YYYY-MM-DD.md`，保留实时原稿快照，支持毫秒级改名回写、路人隐藏与 0 秒跨午夜重算。

法则: 成员完整·一行一文件·父级链接·纯逻辑模块禁止在 import 时加载重型推理库。

[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
