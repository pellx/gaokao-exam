# 2026 年模拟卷续跑

默认识别管线为 **`local-hybrid-v1`**。文字 OCR、版面检测、原页渲染和候选裁剪在本地执行；语义提取、返修和独立复核由控制器 `run_2026_all.py` **直接调用模型 API**。不再创建 OpenCode 会话：Agent 外壳会在每次调用里附加自己的系统提示词和工具定义，现在发给模型的只有控制器自己组装的消息。

- 任务包：`pipeline/tasks_2026.json`，按清单中的 sequence 升序调度，共 284 份有原始附件的试卷；2 个 DOCX 主文件没有页图可供核对，直接标为 blocked，需人工处理。
- 本地模型：`pipeline/models/question_ocr/`。首次运行前按[方法说明](README.md#默认识别方案local-hybrid-v1) 安装 `requirements-ocr.txt` 并执行 `fetch_ocr_models.py`。
- 当前状态：`pipeline/state/status.json` 的 `full_batch`。原 `tasks`（试跑）和 `chinese_batch`（语文）保留历史记录。
- 每卷的调用记录、复核报告、校验报告：`pipeline/runs/<运行时间>/<sequence>/`。
- 本地准备结果：`pipeline/local_cache/<sequence>/`（与运行无关，重启后复用）。
- 输出：`parsed/学科/年份/批次/<标准化原卷文件名>/paper.json` 及 `assets/`，命名规则见 `pipeline/README.md`。

## API 配置

控制器使用 OpenAI 兼容的 `/chat/completions` 接口，只依赖 Python 标准库。配置全部来自环境变量，密钥不写入仓库：

| 变量 | 必需 | 说明 |
|---|---|---|
| `GAOKAO_API_BASE` | 是 | 接口地址，到 `/v1` 为止，例如 `https://api.example.com/v1` |
| `GAOKAO_API_KEY` | 是 | Bearer 密钥 |
| `GAOKAO_MODEL` | 是 | 请求里的模型 ID；**必须支持图片输入**，否则无法对照页图 |
| `GAOKAO_API_EXTRA` | 否 | 合并进每个请求体的 JSON，例如 `{"reasoning_effort": "high"}` |
| `GAOKAO_MAX_TOKENS` | 否 | 单次响应的输出上限；被截断的输出会在同一对话里自动续写 |
| `GAOKAO_REVIEW_PAGES` | 否 | 复核时每次调用核对的页数，默认 4 |
| `GAOKAO_OCR_SLOTS` | 否 | 同时做本地 OCR 的卷数，默认 `逻辑 CPU 数 // 4` |

从项目根目录启动：

```bash
python -I -X utf8 -u pipeline/run_2026_all.py --parallel 3
```

守护进程会在控制器因服务故障退出后重启它：

```bash
python -I -X utf8 pipeline/supervise_2026.py --parallel 8 --ocr-slots 3
```

控制器启动时会先验证三份试跑均已验收、没有其他写入进程，再开始处理，并通过操作系统文件锁避免重复启动。仅准备/校验任务清单（不需要 API 配置）：

```bash
python -I -X utf8 pipeline/run_2026_all.py --prepare-only
```

## 各阶段怎么调用模型

模型没有任何工具，每个阶段都是“控制器组装输入 → 模型返回一个 JSON 对象 → 控制器落盘”。所有调用共用同一段系统提示词（规则 + 数据规范 + Schema），放在最前面，支持前缀缓存的服务只按缓存价计费。

| 阶段 | 发给模型 | 模型返回 | 控制器负责 |
|---|---|---|---|
| 提取 `extract_0` | 每页 OCR 文本、原页图、候选配图 | 题目、材料、共用选项、备注 | `paper`、`source`、`extraction`、`assets` 表、路径和 SHA-256 |
| 校验快修 `fix_<n>_<i>` | 当前题目内容、校验错误 | 编辑操作 `ops` | 应用操作并重新校验；不消耗返修名额，最多 2 次 |
| 复核 `review_<n>_<i>` | 当前题目内容、本段页图、本段配图 | `accept` / `reject` / `blocked` 和问题清单 | 分段调用，全部 accept 才算通过 |
| 定点返修 `extract_<n>` | 当前题目内容、复核报告、报告涉及的页 | 编辑操作 `ops` | 只改报告指出的内容，不整卷重提取 |

- **编辑操作**按同级 id 路径定位节点（如 `q012/p1`），整批操作有一条无效就全部不应用。模型无法修改 `extraction.status`、`paper`、`source` 等控制器字段。
- **补图**：候选配图缺失或裁剪不完整时，模型可以用 `new_assets` 给出归一化坐标，控制器从 210 dpi 原页图裁出并登记。
- **复核分段**：每次调用只核对 `GAOKAO_REVIEW_PAGES` 页及其配图，最后一段另做全卷检查。复核标准不变：每次复核都完整核对全卷，与提取、返修不共享任何上下文。
- **读图证据**：页图和配图由控制器亲自附在请求里，`visual_evidence_<n>.json` 记录每张图的哈希；复核前后 `paper.json` 不得变化。
- **判词**：只认 JSON 里的 `verdict`；非法取值、`accept` 却列出问题，都按无明确结论处理，不会验收。

只有全部分段 accept、读图证据完整并再次通过校验，控制器才把卷子标为 verified。已 verified 且来源哈希未变化的卷子会跳过；已有草稿优先复核。blocked 会保留，不盲目重试。普通任务最多返修两次。

## 并行

`--parallel N` 是同时处理的卷数，各卷的 API 调用并发进行：

- **OCR 槽位**：等 API 响应不占 CPU，本地 OCR 才占。`local_extraction.py` 用 `pipeline/ocr_slots/` 下的文件锁限制同时做 OCR 的卷数，调高 `--parallel` 不会让 CPU 超订；缓存命中的卷不占槽位。
- **互不干扰**：模型不能读写文件，所有写入都由控制器在每卷的文件锁内完成，并行的卷之间没有共享的临时目录。
- **错峰**：相邻两次调用的发起至少间隔 0.5 秒。
- **重试与熔断**：超时、连接失败、429 和 5xx 在客户端内按 5/15/45/120 秒退避重试；重试后仍失败才把该卷标为 paused。连续失败达到 `max(8, 2 × parallel)` 暂停批次；配额耗尽立即暂停。
- **请求超时**：`--timeout` 是单次 API 请求的秒数，默认 900。

并发的上限是服务商的速率和配额，建议从 8 起逐步调高。每次调用的 token 用量记在 `<阶段>_result.json` 的 `usage` 里（含缓存命中数），可据此核算成本。

## 约束

禁止自行解题、擅改原卷、修改原始附件或降低验收标准。58 个没有原始附件的卷目列为 skipped_no_original。不要把语文批次完成误报为整个 2026 年完成。

检查状态时，以 `full_batch.status_counts` 和各任务的 `blocked_reason`、`review_report` 为准。完整结束后还会生成 `pipeline/state/latest_summary.json`。

## 测试

```bash
python -I -X utf8 pipeline/check_ai_stages.py               # API 客户端、各阶段和控制流（假模型，无需网络）
python -I -X utf8 pipeline/check_local_extraction.py        # 本地 OCR 准备与资源清理
python -I -X utf8 pipeline/check_controller_regressions.py  # 续跑状态恢复（需要 raw/ 原卷）
```
