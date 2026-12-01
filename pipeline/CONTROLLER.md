# 2026 年模拟卷续跑

默认识别管线为 **`local-hybrid-v1`**。文字 OCR、版面检测、原页渲染和候选裁剪在模型会话外本地执行；OpenCode 的 `opencode-go/deepseek-v4.1-flash#high` 只负责语义提取、返修和独立复核。提取、返修和独立复核均创建新会话，不调用其他 Agent 模型。

- 任务包：`pipeline/tasks_2026.json`，按清单中的 sequence 升序调度，共 284 份有原始附件的试卷；282 个 PDF 主文件走 `pdf_local`，2 个 DOCX 主文件走 `agent_only`。
- 本地模型：`pipeline/models/question_ocr/`。首次运行前按[方法说明](README.md#默认识别方案local-hybrid-v1) 安装 `requirements-ocr.txt` 并执行 `fetch_ocr_models.py`；模型固定 revision，加载前校验大小和哈希。
- 当前状态：`pipeline/state/status.json` 的 `full_batch`。原 `tasks`（试跑）和 `chinese_batch`（语文）保留历史记录。
- 每卷会话、提示词、复核报告、校验报告：`pipeline/runs/<运行时间>/<sequence>/`。
- 本地准备结果：`pipeline/local_cache/<sequence>/`（与运行无关，重启后复用），含 `agent_bundle.json`、完整 `source_bundle.json`、210 dpi 页图和候选主副本；`prepare.log` 和清理报告在每卷的运行目录。
- 输出：`parsed/学科/年份/批次/<标准化原卷文件名>/paper.json` 及 `assets/`，命名规则见 `pipeline/README.md`。

从项目根目录启动（默认 3 路，每卷 OCR 4 线程）：

```bash
python -I -X utf8 -u pipeline/run_2026_all.py --parallel 3
```

控制器只有 Python 一个实现。原 Windows 原生 C 调度器已移除：瓶颈在 Agent 会话而不在调度，维护两份工作流得不偿失。

该命令会先验证三份试跑均已验收、旧语文控制器没有活动任务，再开始全学科处理。不要同时运行旧的 `backup/scripts/run_2026_chinese_batch.py`。新控制器通过操作系统文件锁避免重复启动。

### 本地准备与 Agent 边界

PDF 页先按“有效字母数字至少 80、异常字形不超过 2%”选择可靠文本层，否则使用 PP-OCRv5 server detection + recognition ONNX，统一从 210 dpi 页图处理。可靠文本层页优先使用合适 PDF 内嵌图框，其余使用 DocLayout-YOLO；所有候选均从原页裁剪并记录页码、PDF 坐标、SHA-256 和非最终 `q_hint`。表格检测只给候选框，不代表单元格结构已提取。

Agent 读取精简 `agent_bundle.json`，禁止重新运行 OCR、重渲染整卷或重复裁剪已有候选；仍需核对原页、语义切题、跨页关系、表格单元格、答案和配图归属。DOCX 的 `agent_only` 路径沿用原规范直接读取源文件，不得伪称执行了本地 OCR。本地阶段失败会写入日志并阻止该卷继续，不静默退回整卷 Agent OCR。

来源哈希和管线版本匹配时复用 OCR 缓存。提取后仅清理本阶段创建、未被 `paper.json` 引用且哈希未变化的候选资源；已有或被修改的资源保留。同名不同内容的既有资源不会被覆盖或误用。

### 多 Agent 并行

`--parallel N` 是同时在跑的 Agent 会话数，实际处理时会有多个 Agent 一起工作，约定如下：

- **OCR 槽位**：Agent 会话主要在等网络，本地 OCR 才占 CPU。`local_extraction.py` 用 `pipeline/ocr_slots/` 下的操作系统文件锁限制同时做 OCR 的卷数（默认 `逻辑 CPU 数 // 4`，`GAOKAO_OCR_SLOTS` 或 控制器/守护进程的 `--ocr-slots` 可覆盖），因此调高 `--parallel` 不会让 CPU 超订；缓存命中的卷不占槽位。
- **独立临时目录**：每卷每个角色只能使用 `pipeline/scratch/<sequence>/extract` 或 `.../review`，不再共用系统临时目录，避免并行 Agent 互相覆盖脚本或读到别卷的渲染页。提示词同时禁止读写其他卷目和结束不属于本会话的进程。
- **错峰启动**：相邻两次 `opencode run` 至少间隔 2 秒，避免几十个独立服务同时起来。
- **熔断随并发缩放**：连续工具/服务错误达到 `max(8, 2 × parallel)` 才暂停批次，一次网络抖动不会让宽批次整体停下；配额耗尽（`go-limit` / `usage limit`）则立即暂停，不再逐卷试错。
- **阶段超时**：单个 Agent 阶段默认 5400 秒（`--timeout` 可调），卡死的会话不会长时间占住并发槽。

守护进程示例：`python -I -X utf8 pipeline/supervise_2026.py --parallel 12 --ocr-slots 3`。并发的上限是 provider 配额而不是本机 CPU，建议从 8 起逐步调高并观察重试和 429。

### 返修与校验快修

- **校验快修**：`paper.json` 未通过控制器校验（Schema、路径、哈希、引用、元数据）时，先开至多 2 次只修 JSON 的短会话（`fix_<返修次数>_<n>`），不消耗返修名额；仍不通过才退回普通返修。
- **定点返修**：复核 reject 后的返修只按复核报告逐项修改现有 `paper.json`，不再整卷重提取；报告指出系统性问题时须全卷排查同类。被复核者改写过的草稿不可信，仍整卷重做。
- 复核标准不变：每次复核都在新会话完整复核全卷。

每卷必须依次完成：本地准备、提取、结构/路径/哈希校验、另一会话独立复核、必要返修和再次复核。只有明确 accept、具备实际读图日志并再次通过校验，才会标为 verified。先检查已有输出，已 verified 且来源哈希未变化的卷子会跳过；已有草稿优先复核。blocked 会保留，不盲目重试。普通任务最多返修两次，连续八个工具/服务错误会暂停后续分派（单卷超时不计入）。

禁止联网补答案、自行解题、擅改原卷、修改原始附件或降低验收标准。58 个没有原始附件的卷目列为 skipped_no_original。不要把语文批次完成误报为整个 2026 年完成。

每个 `opencode run` 必须带 `--standalone`。共用后台服务时，杀掉客户端进程并不会结束服务端会话：被超时放弃的会话会继续执行，甚至在其他卷复核期间改写 `parsed/` 下的资源（2026-11-14 实测出现过英语卷复核改写输出、化学 a020/a022 被旧会话回写）。同时这些僵尸会话会占满 provider 配额，表现为大量 `provider.transport: Timed out waiting for response headers` 重试。改用独立服务后，同一 24 路并发从 4.9 steps/min 恢复到 30.7 steps/min，重试归零。重启批次前先 `opencode service stop` 并确认没有残留 `opencode.exe`。

仅准备/校验任务清单：

```bash
python -I -X utf8 pipeline/run_2026_all.py --prepare-only
```

检查状态时，以 `full_batch.status_counts` 和各任务的 `blocked_reason`、`review_report` 为准。完整结束后还会生成 `pipeline/state/latest_summary.json`。
