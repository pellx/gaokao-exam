# 北京高考试卷库

把北京高考模拟卷（PDF）转成结构化的题目 JSON：每卷一个目录，每道题一个文件。

```text
raw/         原始附件（只在本地，不入库）
parsed/      处理结果
pipeline/    处理管线、清单、格式文档、测试
Index.json   总索引：学科 → 年份 → 类型 → 区县/学校 → 试卷（由 pipeline/build_index.py 生成）
```

## 当前进度

用 `pipeline/progress.py` 统计：处理状态从 `parsed/` 读取，总数取目录清单 `pipeline/manifests/papers_catalog.json`（827 套卷）。`Index.json` 的 `summary` 给出同样的数字。

```bash
python -I -X utf8 pipeline/progress.py          # 总体、按年份、按学科、按类型
python -I -X utf8 pipeline/progress.py --json
```

截至本次更新：`parsed/` 中 166 套卷，全部是 v2 格式，全部对得上目录。

| 状态 | 套数 | 占目录 827 套 |
|---|---|---|
| `verified`（已验收，即完成） | 110 | 13.3% |
| `needs_review`（待人工复核） | 13 | 1.6% |
| `draft`（只完成提取，未经复核） | 43 | 5.2% |
| 未处理 | 661 | 79.9% |

## 输出格式

格式为 `exam-questions/v2`，详见 [格式规范](pipeline/docs/QUESTION_JSON_FORMAT.md)。每卷一个目录：

```text
parsed/数学/2026/一模/math-2026-mock1-dongcheng.pdf/
├── paper.json      试卷信息、来源、资源表、共享材料、题目顺序
├── questions/      每道顶层题一个文件（q001.json …），只有题目内容
├── log.json        全部处理信息：状态、工具、备注、需复核节点、逐题复核记录
└── assets/         配图
```

- 题目文件里不出现状态、备注或 `needs_review`，这些只写在 `log.json`。
- `log.json` 的 `extraction.status` 是这卷的状态：`draft`（机器初稿，未复核）、`needs_review`（有无法确认的内容，见 `nodes`）、`verified`（逐题核对通过）。只有管线程序写 `verified`。
- `paper.id` 是目录条目键 `年份|类型|区县或学校|学科|变体`，与目录清单和 `Index.json` 中的 `entry_key` 一一对应。原始文件名里的 `copy-NN` 不属于卷子身份，不得写进 `paper.id` 或 `paper.variant`，校验器会报错。
- 代码中读取试卷统一用 `pipeline/paper_io.py` 的 `load()`，不要直接解析目录。
- 尚未生成 `paper.json` 的目录（只有 `assets/`）是未完成的结果，不计入进度。

## 处理管线

`pipeline/run.py` 以**题目**为处理单位，而不是整卷：

```text
清单/哈希 → 本地解析 → 结构大纲 → 逐题提取 → 组装+自动检查 → 分档复核 → 定点返修 → 验收
            (CPU 队列)  (每卷 1 次)  (每题 1 次，  (不调模型)      (只复核有    (只改该题)   └→ 人工队列
                                     全部并行)                     风险的题)
```

旧的整卷管线（整卷提取 → 整卷复核 → 整卷返修）已删除，保存在 git 分支 `pipeline-parallel-optimization`（提交 `aea4442`）和 `main`。

### 各阶段

| 阶段 | 模块 | 模型调用 | 做什么 |
|---|---|---|---|
| 清单 | `run.py` `inventory()` | 无 | 从 `manifests/entries.csv`、`files.csv` 生成任务，校验原卷 SHA-256；`--year` 选年份 |
| 本地解析 | `local_parse.py` | 无 | 每页 210 dpi 渲染；可靠文本层（有效字母数字 ≥ 80、异常字形 ≤ 2%）直接读，否则 PP-OCRv5；文本层页优先用内嵌图框，其余用 DocLayout-YOLO 找图表候选并裁图。按原卷哈希缓存，重启不重做 |
| 行编号 | `layout.number_lines()` | 无 | 按阅读顺序给全部文字行编号 `L1…Ln`；双栏页先左栏后右栏；候选图挂到阅读顺序上的前一行 |
| 结构大纲 | `layout.make_plan()`、`prompts.outline_messages()` | 每卷 1 次（快模型） | 模型只用行号回答：有哪些题、各自起止行、共享材料和共用选项、答案解析在哪些行、哪些行不是试题 |
| 覆盖检查 | `layout.make_plan()` | 无 | 每个有文字的行恰好属于一个范围；题号不重复、不倒序；缺号时检查是否合并了题。不通过就带着问题重试一次，仍不通过改用**整页模式**（每题给整页），不会整卷失败 |
| 区域 | `layout.regions()`、`build_units()` | 无 | 行范围 → 每页每栏一个裁剪框；跨栏的题得到两块裁剪 |
| 逐题提取 | `orchestrator.extract()` | 每题/每份材料 1 次（快模型），全部并行 | 输入该题裁剪图、本地文字、候选配图、答案区域、可引用的材料；输出经本地校验，不合格带错误重试一次 |
| 组装与自动检查 | `checks.py`、`orchestrator.accept()` | 无 | `paper`、`source`、资源表、路径、哈希、顶层 `id`/`pages`、答案来源都由程序写；检查题号连续、分值之和、选项数量与字母、答案是否在选项中、未定义引用 |
| 分档复核 | `risk.py`、`orchestrator.review()` | 只对有风险的题 | 见下文 |
| 定点返修 | `checks.apply_ops()` | 只改该题，最多 2 轮 | 复核直接给出字段级改正（编辑操作），程序应用后只复核这一题 |
| 验收 | `orchestrator.accept()` | 无 | 全部题通过所在档位、无遗留自动检查提示、校验通过，才把 `log.json` 写成 `verified` |

### 风险分档

每题的风险分由下列各项相加（`risk.assess`），理由写进 `log.json` 的 `units.<题>.risk_reasons`：

| 因素 | 加分 |
|---|---|
| 区域含 OCR 页（不是可靠文本层） | 0.25 |
| 模型文字与本地文字的相似度 < 0.5 / < 0.8 / < 0.92 | 0.6 / 0.3 / 0.1 |
| 本地文字太少无法比对 | 0.2 |
| 含公式 / 表格 / 配图 | 0.1 / 0.15 / 0.1 |
| 模型自己新建了配图裁剪 | 0.3 |
| 每条自动检查提示（含提取时标的 `needs_review`），最多 3 条 | 0.4 |
| 整页模式 | 1.0 |

- **低**（< `--risk-low`，默认 0.3）：不调模型，直接通过。
- **中**（< `--risk-high`，默认 0.7）：快模型轻复核，返回字段级改正。
- **高**：用 `GAOKAO_MODEL_STRONG` 强复核。

低风险题默认不复核。要求每题至少复核一次时用 `--min-review light`（或 `strong`）。另按 `--sample-rate`（默认 5%）对低风险题抽样强复核，结果记为 `audit: pass/miss`，`status` 给出漏检率，用来判断阈值是否合适。

### 返修与人工队列

复核返回 `reject` 和编辑操作 `ops`（`set` / `unset` / `replace`，路径如 `p1/p2`），程序应用后只复核这一题，最多 2 轮。仍不通过、复核 `blocked`、或通过但节点仍标 `needs_review` 的题进入人工队列：

- 该题在 `log.json` 中记为 `human_queue`，节点路径下登记 `needs_review` 和问题；
- 生成静态页面 `pipeline/review_queue/<entry_key>.html`（不入库），左边裁剪图，右边该题 JSON；
- 含人工队列题的卷是 `needs_review`，不会是 `verified`。

## 安装与配置

```bash
python -m pip install -r pipeline/requirements-ocr.txt     # PyMuPDF、Pillow、numpy、onnxruntime、jsonschema 等
python -I pipeline/fetch_ocr_models.py                      # 下载 PP-OCRv5 与 DocLayout-YOLO ONNX，校验大小与哈希
```

编排、客户端、缓存、检查、风险评分和测试只用标准库；PyMuPDF/Pillow/ONNX 只在本地解析时导入，jsonschema 只在校验时导入。

模型通过 OpenAI 兼容的 `/chat/completions` 接口直接调用，不经过任何 agent 框架，请求里只有管线自己构造的消息。

配置可以写在终端环境变量里，也可以写在项目根目录的 `.env` 文件中：`cp .env.example .env` 后填写。`run.py` 启动时读取 `.env`，终端里已设置的同名变量优先。`.env` 已被 `.gitignore` 排除，不会入库；结果分支也只提交 `parsed/` 和 `Index.json`。

| 环境变量 | 必需 | 说明 |
|---|---|---|
| `GAOKAO_API_BASE` | 是 | 接口地址，到 `/v1` 为止 |
| `GAOKAO_API_KEY` | 是 | Bearer 密钥；只放在环境变量或 `.env`，不写入日志 |
| `GAOKAO_MODEL` | 是 | 快模型，**必须支持图片输入**；用于大纲、提取、轻复核 |
| `GAOKAO_MODEL_STRONG` | 否 | 强模型，用于强复核和抽检；默认同 `GAOKAO_MODEL` |
| `GAOKAO_API_EXTRA` | 否 | 合并进每个请求体的 JSON，如 `{"reasoning_effort": "high"}` |
| `GAOKAO_MAX_TOKENS` | 否 | 单次输出上限；被截断的输出在同一对话中续写 |
| `GAOKAO_STRUCTURED` | 否 | 设为 `1` 时用 `response_format` 结构化输出（仍会本地校验） |
| `GAOKAO_RPM` / `GAOKAO_TPM` | 否 | 全局每分钟请求数 / token 数上限，不设为不限 |
| `GAOKAO_OCR_SLOTS` | 否 | 同时做本地解析的卷数，默认 `逻辑 CPU 数 // 4` |

## 命令

都在项目根目录运行：

```bash
python -I -X utf8 pipeline/run.py run --year 2026 --parallel 8 --publish   # 处理并提交到新的结果分支
python -I -X utf8 pipeline/run.py review --subject 生物 [--dry-run]  # 逐题复核已有的 draft 结果，不重新提取
python -I -X utf8 pipeline/run.py parse --year 2026                # 只做本地解析，预热缓存
python -I -X utf8 pipeline/run.py status [--papers]                # 状态计数、各阶段耗时与 token、抽检漏检率
python -I -X utf8 pipeline/run.py eval --keys '<entry_key>' ...    # 回归评测
python -I -X utf8 pipeline/progress.py                             # 完成情况
python -I pipeline/validate_exam_paper.py parsed/<…>/paper.json    # 校验一卷
python -I -X utf8 pipeline/publish.py publish [--no-push]          # 把 parsed/ 的改动提交到新的结果分支
python -I -X utf8 pipeline/publish.py merge results/<时间> --push   # 把结果分支合并进 main
python -I -X utf8 pipeline/build_index.py [--check] [--commit REV] # 重建或校验 Index.json（不需要 raw/）
python -I -X utf8 -m unittest discover -s pipeline/tests -v        # 测试（只需标准库）
```

`run` 的其他参数：`--risk-low`、`--risk-high`、`--sample-rate`、`--timeout`（单次请求秒数）、`--ocr-slots`、`--replace-drafts`；`--publish` 配合 `--base`（默认 `main`）、`--no-push`。

`review` 的参数：`--keys`、`--subject`、`--year`、`--status`（默认 `draft`，可加 `needs_review`；永不选中 `verified`）、`--limit`、`--parallel`、`--dry-run`，以及与 `run` 相同的 `--publish`。

### 复核已有结果（review）

用于不是本管线提取、只完成了提取的结果（现有 `draft`）。不重新提取，逐个单元核对：

- 每道顶层题、每份材料、每个共用选项组是一个单元。给模型的是：该节点 `pages` 所列的整页原图、按题号在答案页中定位到的答案页（定位不到时附全部候选答案页，最多 8 页）、已引用的配图、本地文字和节点 JSON。
- 一律用强模型复核，有问题时以编辑操作定点返修，最多 2 轮；不能新建或重裁配图，配图有问题进人工队列。
- 全部单元通过且校验无误才写 `verified`，否则写 `needs_review` 并生成人工队列页面。原有备注保留，追加一条复核记录。`assets/` 不动。
- 原卷必须是结果 `source.file` 指向的那个文件，且 SHA-256 一致，否则该卷跳过（`missing_source` / `hash_mismatch`）。

### 跳过与覆盖

- `log.json` 写着 `verified`：跳过，永不改写。
- 输出目录已有不是本管线写入的结果（或写入后被人改过，按目录内容哈希判断）：跳过并记为 `kept_existing`；确认可以覆盖时加 `--replace-drafts`，该卷会**从头重新提取**。现有的 43 份 `draft` 和 13 份 `needs_review` 都属于这种情况；要核对它们而不是重新提取，用下面的 `review`。
- 主文件不是 PDF：记为 `unsupported`。
- 写入顺序为题目文件 → `paper.json` → `log.json`，状态最后落盘。`assets/` 中同名文件会被覆盖，不再引用的旧文件不删除。

## 提交处理结果

处理结果不直接提交到 `main`，而是每批提交到一个新的**结果分支**，审阅后再合并。

```text
main ──●─────────────────────────●──  合并提交：parsed/ 取自结果分支，Index.json 从合并后的内容全量重建
        \                       /
         ●  results/20261201-153000：只改 parsed/ 和 Index.json（增量）
```

**发布**：`run --publish`，或处理完后单独运行 `publish.py publish`。

- 把磁盘上的 `parsed/` 与 `main` 比较，凡有文件不同的卷目录（新增、更新或删除）整卷收入这一批。
- 在 `main` 之上新建分支 `results/<时间>`（可用 `--branch` 指定），只有一个提交，只改动这些卷目录和 `Index.json`。`pipeline/`、`raw/` 和其他文件都不进这个提交。
- 这个分支上的 `Index.json` 是**增量**（`exam-library-index-delta/v2`），只写这一批：新增、更新的试卷节点（与全量索引中的试卷节点同形）、删除的卷，以及本批汇总。
- 默认推送到 GitHub；`--no-push` 只在本地建分支。
- 不切换分支，不改工作区和暂存区，`main` 不会移动。

**合并**：`publish.py merge results/<时间> [--into main] [--push]`。

- 生成一个合并提交：`parsed/` 的改动取自结果分支，`Index.json` 从合并后的内容全量重建（不需要原卷）。
- 拒绝合并的情况：结果分支改了 `parsed/` 和 `Index.json` 以外的文件；`main` 在分支创建之后也改了同一卷目录；增量里列出的卷与分支实际改动的卷目录、内容摘要或状态对不上（这三种都需要重新发布）。
- 不加 `--push` 只改本地 `main`。若 `main` 正被检出，则以快进方式更新工作区，工作区有冲突的改动时会拒绝。

## 日志、速度与准确率

- **运行汇总**：`run` 结束时打印，之后随时用 `status` 查看。包括各状态卷数、各题的“状态/档位”计数、每个阶段的调用次数、缓存命中、耗时与 token、抽检漏检率。阶段耗时是各次调用耗时之和，不是墙钟时间；比较速度请用 `time` 测整批运行。
- **每卷记录**：`log.json` 的 `units` 记下每道题的档位、风险分与理由、复核模型、返修轮数、抽检结果和发现的问题；`processing.runs` 记下每次提取或复核的起止时间、墙钟用时、模型调用数、缓存命中和 token。`status --papers` 显示每卷墙钟用时。
- **运行状态库** `pipeline/state/pipeline.db`（SQLite）：`papers`、`units`、`calls`（每次调用的阶段、模型、token、耗时）。
- **准确率**：`eval` 把已验收的卷重跑到 `pipeline/state/eval/<时间>/`（不写 `parsed/`），与已验收结果逐题比较题干、选项、答案、解析的相似度，以及缺题、多题和配图归属；完整报告在该目录的 `eval.json`。改提示词、换模型或调阈值时用它判断好坏。

## 缓存、续跑与限速

- 模型调用缓存 `pipeline/state/cache.db`：以模型、请求参数、提示词版本、完整消息和图片哈希为键。中断后重跑，已完成的调用直接命中；改了某个提示词，只重做依赖它的调用。本地解析结果按原卷哈希缓存在 `pipeline/local_cache/`。
- `pipeline/state/controller.lock` 防止同时运行两个控制器。
- `--parallel N` 限制的是同时进行的模型调用数，不是卷数；卷内各题、卷与卷之间共用一个调用池。本地解析是独立的 CPU 队列，`pipeline/ocr_slots/` 的文件锁防止跨进程超订 CPU。
- 全局令牌桶按 `GAOKAO_RPM` / `GAOKAO_TPM` 放行；429 时速率减半并按 `Retry-After` 暂停所有线程，之后每次成功恢复 10%。超时、连接失败和 5xx 按 5/15/45/120 秒退避重试。配额耗尽立即停止派发，相关卷记为 `paused`，下次运行从缓存续上。

## 提示词与忠实性

所有调用共用同一段系统提示词（规则 + 格式文档 + 节点 Schema），放在最前面以利用前缀缓存。只提取、不解题、不补答案、不更正原卷；标点照原卷；公式写 LaTeX；表格逐格录入；答案只能来自原卷或答案文件。提示词全部在 `pipeline/prompts.py`，改动后提高 `PROMPT_VERSION` 可强制重做。

禁止自行解题、擅改原卷、修改原始附件或降低验收标准。不要为了试新提示词直接覆盖已验收结果，用 `eval`。

## 原卷目录与命名

原始附件放在 `raw/<学科>/<年份>/<零模|一模|二模|三模|真题>/` 下，例如 `raw/数学/2026/一模/math-2026-mock1-dongcheng.pdf`。处理结果用同样的层级，以原卷完整文件名（含扩展名）作为目录名。

文件名格式为 `[subject]-[year]-[paper-type]-[district].<extension>`，全部小写 ASCII：

- `subject`：语文 `chinese`、数学 `math`、英语 `english`、物理 `physics`、化学 `chemistry`、生物 `biology`、政治 `politics`、历史 `history`、地理 `geography`。
- `paper-type`：零模 `mock0`、一模 `mock1`、二模 `mock2`、三模 `mock3`、高考真题 `gaokao`。
- `district`：区县拼音，如 `dongcheng`、`xicheng`、`chaoyang`、`haidian`、`fengtai`、`shijingshan`、`tongzhou`、`shunyi`、`changping`、`daxing`、`fangshan`、`mentougou`、`huairou`、`pinggu`、`miyun`、`yanqing`、`yanshan`。

同名但不同的试卷，追加学校或变体标记，如 `chinese-2026-mock2-haidian-variant-chaloubuque.pdf`、`math-2026-mock3-xicheng-school-beishidaerfuzhong.pdf`。仍不能区分时追加 `copy-01`、`copy-02`。

`copy-NN` 只是下载时的防重名序号：同一个目录条目从不同来源下载到多个附件时会出现，内容通常是同一套卷子（也可能是源站挂错的其他学科卷）。它不是卷子身份的一部分，每个目录条目只应有一份处理结果。目前清单中有 268 个条目带多个 `copy` 附件，全部在 2024 年（128 个）和 2025 年（140 个）。

## 清单与索引

- `pipeline/manifests/entries.csv`、`files.csv`：目录条目和下载到的附件（含本地路径、来源 URL、SHA-256），是 `run.py` 的任务来源。
- `pipeline/manifests/papers_catalog.json`：827 条去重卷目（目录题数、核查状态、来源 URL）。
- `pipeline/manifests/source_pages.json`：81 条来源网页记录。
- `Index.json`（`exam-library-index/v2`，格式详见 [INDEX_FORMAT.md](pipeline/docs/INDEX_FORMAT.md)）：
  - 分层：`subjects.<学科>.years.<年份>.kinds.<类型>.regions.<区县或学校>.papers[]`，每层都有 `summary`（总数、各状态数、完成率、题数）。
  - 每张试卷：条目键、标题、区县/学校/变体、学年、状态；目录信息（目录题数与核查状态）；出处列表（来源网页与各下载附件的 URL、本地路径、大小、SHA-256、下载状态，标出结果实际用的是哪一份、哪些是 copy 重复附件）；结果信息（路径、页数、顶层题与小题数、按题型计数、有答案/解析的小题数、总分、材料、配图、内容摘要哈希、与目录题数是否一致）；复核信息（需复核节点、人工队列题数、各档位与状态计数）；处理信息（工具、各次运行的起止时间、墙钟用时、模型调用与 token，未知为 null）。
  - 状态共 6 种：`verified`、`needs_review`、`draft`、`invalid`、`unprocessed`（有原卷未处理）、`no_original`（只有来源网页）。未处理的试卷也在树中。
  - 顶层 `summary` 按学科、年份、类型汇总；`anomalies` 列出只有配图的目录、读不了的结果、对不上目录的结果等。
  - 只由仓库内容生成（清单 + `parsed/`），不读 `raw/`，任何机器对同一提交生成的结果相同。`--commit REV` 从某个提交生成，`--check` 校验。结果分支上是增量，合并时全量重建。

## 已知问题

- 根目录 `Index.json` 还是旧格式（v1），需要运行一次 `build_index.py` 重建；`main` 还停在旧管线，`pipeline-v2` 完成生物复核和索引重建后将取代它。
- 清单阶段会把一个条目的全部附件作为同一卷的来源（第一个作主文件），对重复的 `copy` 附件来说等于把同一套卷子喂两遍。处理 2024、2025 年之前需要先改为只取一份。
- 不保存每次模型调用的完整提示词与回复。旧结果没有 `processing` 记录，索引中的用时为 null。
- `parsed/` 中有 5 个目录只有 `assets/`、没有 `paper.json`（2026 一模化学西城、东城、丰台，地理丰台、西城）。
