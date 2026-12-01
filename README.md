# 北京高考试卷库

根目录只保留 `raw/`（原始附件）、`parsed/`（处理结果）、`pipeline/`（当前方法）、`backup/`（历史档案）和 `Index.json`（总文件索引）。生成或校验索引：

```powershell
python -I pipeline/build_index.py
```

```powershell
python -I pipeline/build_index.py --check
```

## 处理管线 pipeline-v2

新提取由 `pipeline/run.py` 完成，以**题目**为处理单位：本地解析（文本层或 PP-OCRv5、版面检测、裁图）→ 每卷一次结构大纲（模型只用行号回答）→ 每题一次提取，全部并行 → 程序组装与自动检查 → 按风险分档复核（低风险不调模型，中风险快模型轻复核，高风险强模型复核，并按比例抽检低风险题）→ 只返修出问题的那道题 → 仍不通过的进入人工队列。路径、SHA-256、`source`、资源表等全部由程序计算，只有程序能写 `verified`。

```bash
python -I -X utf8 pipeline/run.py run --year 2026 --parallel 8
python -I -X utf8 pipeline/run.py status
```

结果格式为 `exam-questions/v2`：每卷目录下 `paper.json`（试卷级数据与题目列表）、`questions/<题目ID>.json`（每道顶层题一个文件）、`log.json`（全部处理信息与状态），见 [格式规范](pipeline/docs/QUESTION_JSON_FORMAT.md)。已有 v1 结果可用 `pipeline/convert_v1_to_v2.py` 无损转换。配置、风险分档、缓存续跑、限速和回归评测见 [pipeline/README.md](pipeline/README.md)。

## 试卷目录规则

原始试卷统一放在 `raw/` 下，按“学科 → 年份 → 考试类型 → 试卷文件”整理：

```text
raw/
└── <学科>/
    └── <年份>/
        ├── 零模/
        ├── 一模/
        ├── 二模/
        ├── 三模/
        └── 真题/
```

例如：`raw/数学/2026/一模/math-2026-mock1-dongcheng.pdf`。

已处理的结果采用相同的“学科 → 年份 → 考试类型”顺序，并以标准化原卷完整文件名（含原扩展名）作为结果包目录名；目录内保留 `paper.json`、`questions/`、`log.json`（v2；尚未转换的 v1 结果只有 `paper.json`）和关联的 `assets/`：

```text
parsed/
└── 数学/2026/一模/math-2026-mock1-dongcheng.pdf/
    ├── paper.json
    ├── questions/
    ├── log.json
    └── assets/
```

尚未生成 `paper.json` 的不完整处理结果，也会按对应原卷目录保留已有的 `assets/`，不视为已完成结果。

文件名使用小写 ASCII 英文字母、数字和连字符，格式为：

```text
[subject]-[year]-[paper-type]-[district].<extension>
```

- `subject` 使用英文科目名：语文 `chinese`、数学 `math`、英语 `english`、物理 `physics`、化学 `chemistry`、生物 `biology`、政治 `politics`、历史 `history`、地理 `geography`。
- `year` 使用四位年份。
- `paper-type` 使用英文类型标记：零模 `mock0`、一模 `mock1`、二模 `mock2`、三模 `mock3`、高考真题 `gaokao`。
- `district` 使用区县拼音全小写：东城 `dongcheng`、西城 `xicheng`、朝阳 `chaoyang`、海淀 `haidian`、丰台 `fengtai`、石景山 `shijingshan`、通州 `tongzhou`、顺义 `shunyi`、昌平 `changping`、大兴 `daxing`、房山 `fangshan`、门头沟 `mentougou`、怀柔 `huairou`、平谷 `pinggu`、密云 `miyun`、延庆 `yanqing`、燕山 `yanshan`。
- 保留原文件后缀，并统一为小写。

### 重名处理

基础格式相同但实际试卷不同的文件，在文件名末尾追加学校和/或变体的拼音标记，例如：

```text
chinese-2026-mock2-haidian-variant-chaloubuque.pdf
math-2026-mock3-xicheng-school-beishidaerfuzhong.pdf
```

若学校和变体标记仍不能区分同名文件，再追加 `copy-01`、`copy-02` 等序号。非重名文件不追加这些标记。该规则用于保留同一区县、学科和批次下的多份学校卷、补充卷及不同附件，不覆盖或丢弃原文件。

### 特殊类别

- 现有资料中包含零模，因此保留 `零模/` 目录，并在文件名中标为 `mock0`。
- `真题/` 目录用于高考真题，文件名类型标记为 `gaokao`。当前原始附件清单以 2024—2026 年模拟卷为主；没有真题文件时该目录可以暂不存在。
- 来源网页不是试卷附件，历史快照归档在 `backup/data/original_downloads/source_pages/`。

## 总索引 Index.json

`Index.json` 是整个仓库唯一的索引，由 `pipeline/build_index.py` 从磁盘现状生成，主要字段：

- `catalog`：827 条去重卷目名录，含年份、批次、区县/学校、科目、标题、题数、核查状态与来源 URL；原始数据在 `pipeline/manifests/papers_catalog.json`。
- `source_pages`：81 条来源网页记录，含页面文件名、来源 URL、大小与 SHA-256；原始数据在 `pipeline/manifests/source_pages.json`。网页快照本体在本地归档 `backup/data/original_downloads/source_pages/`，不入库。
- `papers`：已处理的 190 份结果，含 `paper.json` 路径、SHA-256、抽取状态（verified 110、needs_review 13、draft 67）和队列状态（verified 88、blocked 3、paused 10、pending 183）。
- `unprocessed_raw_files`：尚未处理的 829 份原卷。
- `files`：`raw/` 与 `parsed/` 下全部 4606 个文件的路径、大小和哈希。
- `errors`：索引时发现的问题，当前为 0 条。

## 清单与维护

原始附件按 `.gitignore` 只留在本地，不入库；不同工作副本的 `raw/` 内容可能不同，`Index.json` 的 `raw_files` / `unprocessed_raw_files` 以生成本索引时的副本为准。

`pipeline/manifests/files.csv` 记录当前工作副本的原卷实际路径；其中 81 条来源网页记录的 `local_path` 定位到根目录 `Index.json`，详情见其 `source_pages` 字段。题目 JSON、任务清单中的原卷引用应随文件移动同步更新。旧下载、目录重组和网页索引脚本仅作为历史档案保存在 `backup/scripts/`，不属于当前处理入口。后续 2026 年任务生成器会将结果写入 `parsed/` 目录结构。

控制器参数、断点续跑和故障策略见 [pipeline/README.md](pipeline/README.md)。
