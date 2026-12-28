# diarize/
> L2 | 父级: ../CLAUDE.md

离线转写的领域包：一批录音进，带说话人的文字并进各自日期的笔记。由 `../batch_worker.py` 驱动。
三个听觉模型都在本机运行：Silero 找人声，Pyannote 3.0 分割说话人，CAM++ 提取声纹。
实时引擎借用其中四个文件：`audio_io`、`models`、`speaker_model`、`voiceprint_db`。

## 数据流
```
录音文件 → audio_io 解码 → turns 切句段 → speaker_model 取声纹 → voiceprint_db 认人与聚类 → ../asr 识别
        → align_merge 与实时记录对时、合并 → note_sync 生成记录行 → writer 落盘并读回核对
```

## 成员清单
- `__init__.py`: 包入口。只转出轻量的纯逻辑，要加载模型的模块由使用者自己导入。
- `pipeline.py`: 主流程。切出谁在什么时候说 → 全部文件一起认人 → 逐文件识别并留试听片段。一个文件坏了只影响它自己。
- `audio_io.py`: 音频读写口。所有读取都从头顺序解码，分窗与取段共用一条时间轴；坏包以等长静音补位。
- `turns.py`: 句段几何。把人声拼紧供模型切分，再映射回原时间轴，合成长短合适的句段。
- `speaker_model.py`: 三个听觉模型的封装。哪里有人声，谁在什么时候说，声音像谁。
- `voiceprint_db.py`: 声纹名录(SQLite)与陌生人聚类。本人与熟人各存多份样本，陌生人编为说话人 A/B/C。
- `models.py`: 分声模型的下载、校验与定位。
- `media_time.py`: 推断录音的开始时刻。依次看文件名、容器元数据、文件时间，互相核对。
- `checkpoint.py`: 断点存储(SQLite)。已切好的窗口与已识别的句子不必重算；参数或模型变了就是另一条记录。
- `align_merge.py`: 用实时记录锁定录音笔的时钟偏差，再合并两份记录。重叠处不重复，也不丢任何一方。
- `session_store.py`: 单日会话档案的存取。`.meta/YYYY-MM-DD.session.json` 是离线句段、说话人与实时原话的真相源。
- `note_sync.py`: 笔记与档案的双向同步，纯逻辑。人改过的字、名字、删掉的行收回档案；档案渲染成记录行。
- `writer.py`: 写回层。每次改动先收下笔记上的人工改动，再改档案，再渲染落盘并读回核对。

[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
