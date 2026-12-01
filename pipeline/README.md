# 试卷处理管线 pipeline-v2

把北京高考模拟卷 PDF 转成 `exam-questions/v2` 题目 JSON（格式见 [docs/QUESTION_JSON_FORMAT.md](docs/QUESTION_JSON_FORMAT.md)）。**处理的基本单位是题目，不是整卷**：每道题单独提取、按风险分档复核、只返修出问题的那一道。旧管线（整卷提取 → 整卷复核 → 整卷返修）保存在 git 分支 `pipeline-parallel-optimization` 的提交 `aea4442`。

```text
清单/哈希 → 本地解析 → 结构大纲 → 逐题提取 → 组装+自动检查 → 分档复核 → 定点返修 → 验收
            (CPU 队列)  (每卷 1 次   (每题 1 次， (不调模型)      (只复核有    (只改该题)   └→ 人工队列
                        小调用)      全部并行)                     风险的题)
```

## 各阶段

| 阶段 | 模块 | 模型调用 | 做什么 |
|---|---|---|---|
| 清单 | `run.py` `inventory()` | 无 | 从 `manifests/entries.csv`、`files.csv` 生成任务，校验原卷 SHA-256；`--year` 选年份 |
| 本地解析 | `local_parse.py` | 无 | 每页：210 dpi 渲染；可靠文本层（有效字母数字 ≥ 80、异常字形 ≤ 2%）直接读，否则 PP-OCRv5；行框；文本层页优先内嵌图框，其余用 DocLayout-YOLO 找图和表格候选；裁出候选图。按原卷哈希缓存在 `local_cache/`，重启不重做 |
| 行编号 | `layout.number_lines()` | 无 | 按阅读顺序给全部文字行编号 `L1…Ln`；双栏页（北京卷多为 A3 横版两栏）先左栏后右栏；每个候选图挂到阅读顺序上的前一行 |
| 结构大纲 | `layout.make_plan()`、`prompts.outline_messages()` | 每卷 1 次（快模型） | 模型只用行号回答：有哪些题、各自的起止行、共享材料和共用选项、答案解析在哪些行、哪些行不是试题内容 |
| 覆盖检查 | `layout.make_plan()` | 无 | 每个有文字的行必须恰好属于一个范围；题号不得重复、倒序；缺号时若前一题范围里出现缺的题号行，判为合并错题。不通过就带着问题重试一次，仍不通过则该卷改用**整页模式**（每题给整页而不是裁剪），不会整卷失败 |
| 区域 | `layout.regions()`、`build_units()` | 无 | 行范围 → 每页每栏一个裁剪框（行框并集，扩到栏宽，加上落在其中的候选图），跨栏的题得到两块裁剪，而不是一个跨栏的大框 |
| 逐题提取 | `orchestrator.extract()` | 每题/每份材料 1 次（快模型），全部并行 | 输入该题的裁剪图、本地文字、候选配图、答案区域、可引用的材料 ID。输出本地校验（`checks.unit_errors`）；不合格带错误重试一次 |
| 组装与自动检查 | `checks.py`、`orchestrator.accept()` | 无 | `paper`、`source`、资源表、路径、SHA-256、顶层 `id`/`pages`、答案来源都由程序写；检查题号连续、分值之和、选项数量与字母、答案是否在选项中、未定义引用 |
| 风险分档复核 | `risk.py`、`orchestrator.review()` | 只对有风险的题 | 见下文 |
| 定点返修 | `checks.apply_ops()` | 只改该题，最多 2 轮 | 复核直接给出改正后的字段值（编辑操作），程序应用后只复核这一题 |
| 验收 | `orchestrator.accept()` | 无 | 全部题通过所在档位、无遗留自动检查提示、Schema 与语义校验通过，才把 `log.json` 写成 `verified` |

## 风险分档

每题的风险分由下列各项相加（`risk.assess`），理由写进 `log.json` 的 `units.<题>.risk_reasons`：

| 因素 | 加分 |
|---|---|
| 区域含 OCR 页（不是可靠文本层） | 0.25 |
| 模型文字与该区域本地文字的相似度 < 0.5 / < 0.8 / < 0.92（文本层页上这就是“幻觉检测”） | 0.6 / 0.3 / 0.1 |
| 本地文字太少无法比对 | 0.2 |
| 含公式 / 表格 / 配图 | 0.1 / 0.15 / 0.1 |
| 模型自己新建了配图裁剪 | 0.3 |
| 每条自动检查提示（含提取时标的 `needs_review`），最多 3 条 | 0.4 |
| 整页模式 | 1.0 |

- **低**（< `--risk-low`，默认 0.3）：不调模型，直接通过。
- **中**（< `--risk-high`，默认 0.7）：轻复核，快模型看裁剪图和 JSON，返回字段级改正。
- **高**：强复核，用 `GAOKAO_MODEL_STRONG`。

旧标准是“每卷都经独立复核”。低风险题不复核放宽了这一点；需要保持旧标准时用 `--min-review light`（每题至少轻复核）或 `--min-review strong`（每题强复核）。另外按 `--sample-rate`（默认 5%）对低风险题确定性抽样做强复核，结果记为 `audit: pass/miss`，`run.py status` 给出漏检率，用来判断阈值是否合适；抽检发现的问题照常返修。

## 返修与人工队列

复核返回 `reject` 和编辑操作 `ops`（`set` / `unset` / `replace`，路径如 `p1/p2`），程序应用到该题副本、重新做程序字段和本地校验，再只复核这一题；最多 2 轮。仍不通过、复核 `blocked`、或复核通过但节点仍标 `needs_review` 的题进入人工队列：

- 该题在 `log.json` 中记为 `human_queue`，节点路径下登记 `needs_review` 和问题；
- 生成静态页面 `pipeline/review_queue/<entry_key>.html`（不入库），左边是裁剪图，右边是该题 JSON；
- 含人工队列题的卷是 `needs_review`，永远不会是 `verified`。

## 安装与配置

```bash
python -m pip install -r pipeline/requirements-ocr.txt     # PyMuPDF、Pillow、numpy、onnxruntime、jsonschema 等
python -I pipeline/fetch_ocr_models.py                      # PP-OCRv5 与 DocLayout-YOLO ONNX，校验大小与哈希
```

编排、客户端、缓存、检查、风险评分和测试只用标准库；PyMuPDF/Pillow/ONNX 只在 `local_parse.py`（及其调用的 `local_ocr.py`）里按需导入，jsonschema 只在校验时导入。

| 环境变量 | 必需 | 说明 |
|---|---|---|
| `GAOKAO_API_BASE` | 是 | OpenAI 兼容接口地址，到 `/v1` 为止 |
| `GAOKAO_API_KEY` | 是 | Bearer 密钥；不写入仓库、不写入日志 |
| `GAOKAO_MODEL` | 是 | 快模型，**必须支持图片输入**；用于大纲、提取、轻复核 |
| `GAOKAO_MODEL_STRONG` | 否 | 强模型，用于强复核和抽检；默认同 `GAOKAO_MODEL` |
| `GAOKAO_API_EXTRA` | 否 | 合并进每个请求体的 JSON，如 `{"reasoning_effort": "high"}` |
| `GAOKAO_MAX_TOKENS` | 否 | 单次输出上限；被截断的输出在同一对话中续写 |
| `GAOKAO_STRUCTURED` | 否 | 设为 `1` 时用 `response_format` JSON Schema 结构化输出（仍会本地校验） |
| `GAOKAO_RPM` / `GAOKAO_TPM` | 否 | 全局每分钟请求数 / token 数上限，0 或不设为不限 |
| `GAOKAO_OCR_SLOTS` | 否 | 同时做本地解析的卷数，默认 `逻辑 CPU 数 // 4` |

## 命令

都在项目根目录运行：

```bash
python -I -X utf8 pipeline/run.py run --year 2026 --parallel 8            # 处理（可加 --keys、--limit、--min-review light）
python -I -X utf8 pipeline/run.py parse --year 2026                       # 只做本地解析，预热缓存
python -I -X utf8 pipeline/run.py status [--papers]                       # 各状态计数、各阶段耗时与 token、抽检漏检率
python -I -X utf8 pipeline/run.py eval --keys '<entry_key>' ...           # 回归评测
python -I -X utf8 -m unittest discover -s pipeline/tests -v               # 测试（只需标准库）
python -I pipeline/validate_exam_paper.py parsed/<…>/paper.json           # 校验一卷（v1 文件或 v2 目录）
python -I -X utf8 pipeline/convert_v1_to_v2.py --all parsed/ --check      # v1 → v2 转换，见格式文档第 12 节
```

`run` 的其他参数：`--risk-low`、`--risk-high`、`--sample-rate`、`--timeout`（单次请求秒数）、`--ocr-slots`、`--replace-drafts`。

## 跳过与覆盖规则

- `log.json` 写着 `verified`，或尚未转换的 v1 `paper.json` 的 `extraction.status` 为 `verified`：跳过，永不改写。
- 输出目录已有不是本管线写入的结果（或写入后被人改过，按目录内容哈希判断）：跳过并记为 `kept_existing`，确认可以覆盖时加 `--replace-drafts`。
- 主文件不是 PDF：记为 `unsupported`；非 PDF 的附加文件不处理，并写入备注。
- 写入顺序为题目文件 → `paper.json` → `log.json`，状态最后落盘。`assets/` 中同名文件会被本次结果覆盖，不再引用的旧文件不删除。

## 缓存、状态与续跑

- **内容寻址缓存** `pipeline/state/cache.db`：每次模型调用以 sha256(模型 ID、请求参数、提示词版本、完整消息文本、每张图的哈希) 为键，只缓存能解析为 JSON 的回复。崩溃或中断后重跑，已完成的调用直接命中缓存；改了某个提示词，只有依赖它的调用会重做。本地解析结果按原卷哈希缓存在 `pipeline/local_cache/`。
- **运行状态** `pipeline/state/pipeline.db`（SQLite，WAL，单连接加锁写入）：`papers`（状态、模式、写入时的目录哈希）、`units`（状态、档位、风险分、返修轮数、抽检结果）、`calls`（阶段、模型、token 含缓存命中、耗时）。
- `pipeline/state/controller.lock` 是操作系统文件锁，防止同时运行两个控制器；进程退出即释放。

## 并发与限速

- `--parallel N` 限制的是**同时进行的模型调用数**，不是卷数；卷内各题、卷与卷之间都在同一个调用池里并行。
- 本地解析是独立的 CPU 队列，在模型阶段之前先行；`pipeline/ocr_slots/` 的文件锁让跨进程（如 `run` 与 `eval` 同时跑）也不超订 CPU。
- 全局令牌桶按 `GAOKAO_RPM` / `GAOKAO_TPM` 放行请求；遇到 429 时速率减半并按 `Retry-After` 暂停所有线程，之后每次成功恢复 10%。超时、连接失败和 5xx 在客户端内按 5/15/45/120 秒退避重试。配额耗尽立即停止派发，相关卷记为 `paused`，下次运行从缓存续上。

## 回归评测

`eval` 把选中的、已 verified 的卷重新跑一遍，输出到临时目录（默认 `pipeline/state/eval/<时间>/`，绝不写 `parsed/`），与已验收结果逐题比较：题干、选项、答案、解析的文字相似度，缺题与多题，配图归属（按页码和框重叠匹配）。完整报告在该目录的 `eval.json`。改提示词、换模型或调阈值时，用它判断是否变好。评测共用模型缓存，未改动的部分不重复花费。

## 提示词与忠实性

所有调用共用同一段系统提示词（规则 + 格式文档 + 节点 Schema），放在最前面以利用服务商的前缀缓存。规则沿用旧管线：只提取、不解题不补答案不更正原卷；标点照原卷；公式写 LaTeX；表格逐格录入；答案只能来自原卷或答案文件，禁止 `inferred`。提示词全部在 `prompts.py`，改动后提高 `PROMPT_VERSION` 可强制全部重做。

## 文件

| 文件 | 内容 |
|---|---|
| `run.py` | 命令行入口、清单 |
| `orchestrator.py` | 队列、逐题提取、分档复核、返修、验收、人工队列页面 |
| `layout.py` | 行编号、阅读顺序、大纲检查、整页模式、裁剪区域 |
| `prompts.py` | 全部提示词与结构化输出 Schema |
| `gateway.py` | 模型调用：缓存、限速、用量记录、配额停止 |
| `llm_client.py` | 标准库 OpenAI 兼容客户端、令牌桶限速器 |
| `checks.py` | 题目节点本地校验、程序字段、编辑操作、自动检查 |
| `risk.py` | 风险评分、分档、抽样 |
| `store.py` | SQLite 状态与缓存、控制器锁 |
| `evaluate.py` | 回归评测比较 |
| `paper_io.py` | v2 目录的读写、拆分与重组（唯一了解 v2 文件布局的模块） |
| `validate_exam_paper.py` | v1/v2 校验 |
| `convert_v1_to_v2.py` | v1 → v2 无损转换 |
| `local_parse.py`、`local_ocr.py` | 本地解析与 OCR/版面模型 |
| `build_index.py` | 重建根目录 `Index.json` |

## 约束

禁止自行解题、擅改原卷、修改原始附件或降低验收标准。只有程序能写 `verified`。原始附件始终只读。不要为了试新提示词直接覆盖已验收结果，用 `eval`。
