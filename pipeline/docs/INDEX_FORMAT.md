# 试卷库索引 Index.json 格式 v2

根目录 `Index.json` 是整个试卷库的总索引，格式标识 `exam-library-index/v2`，由 `pipeline/build_index.py` 生成。它按
**学科 → 年份 → 考试类型 → 区县/学校 → 试卷** 分层，每一层带一个小汇总，试卷节点下是这套卷的目录信息、出处、结果、复核和处理信息。

## 1. 数据来源与确定性

索引**只由仓库内容决定**：

| 来源 | 用途 |
|---|---|
| `pipeline/manifests/papers_catalog.json` | 目录（827 条），决定树里有哪些试卷；题数、核查状态、来源网页 |
| `pipeline/manifests/entries.csv` | 序号、区县、条目状态 |
| `pipeline/manifests/files.csv` | 每个下载附件的 URL、本地路径、大小、SHA-256、下载状态 |
| `pipeline/manifests/source_pages.json` | 只保存了来源网页的条目 |
| `parsed/` | 处理结果，一律经 `paper_io.load()` 读取；`log.json` 另读 `units` 与 `processing` |

- **不读 `raw/`**（原始附件不入库、各机器不同），也不读 `pipeline/state/`。出处信息全部取自清单。
- 同一提交在任何机器上（有没有 `raw/` 都一样）生成的索引完全相同，只有 `generated_at`、`generated_from` 不同。
- 从工作区构建与从一个 git 提交构建（`--commit`），只要内容相同，结果也相同。工作区在 git 仓库内时，未跟踪的文件计入、被 `.gitignore` 忽略的文件不计入。
- 键的顺序固定：学科按 语文、数学、英语、物理、化学、生物、政治、历史、地理；年份从新到旧；类型按 零模、一模、二模、三模；区县/学校先按区县（东城、西城、朝阳、海淀……），同一区县内区统考在前、学校在后；试卷按变体名。

```bash
python -I pipeline/build_index.py                        # 从工作区重建，写 Index.json
python -I pipeline/build_index.py --commit main          # 从某个提交重建
python -I pipeline/build_index.py --check                # 校验 Index.json 是否最新（忽略 generated_at/generated_from）
python -I pipeline/build_index.py --commit main --check  # 校验 main 上提交的 Index.json
python -I pipeline/build_index.py --output /tmp/x.json   # 写到别处
```

## 2. 顶层

| 字段 | 说明 |
|---|---|
| `format` | 固定 `exam-library-index/v2` |
| `generated_at` | 生成时间（UTC，ISO 8601） |
| `generated_from` | 内容来源：`{"kind": "working_tree", "head": 当时的 HEAD}`、`{"kind": "commit", "commit", "tree"}`，或合并时的 `{"kind": "merge", "into", "branch", "parents"}` |
| `pipeline` | 管线版本与相关文件路径（README、入口、题目格式、Schema、本文档、清单、重建命令） |
| `status_legend` | 各状态的中文说明 |
| `summary` | 全局汇总，见第 4 节 |
| `subjects` | 分层树，见第 3 节 |
| `anomalies` | 不在树里的异常，见第 8 节 |

## 3. 分层树

```text
subjects.<学科>                 {summary, years}
  years.<年份>                  {summary, kinds}
    kinds.<考试类型>            {summary, regions}
      regions.<区县或学校>      {district, summary, papers}
        papers[]                试卷节点（第 5 节）
```

`regions` 的键是目录的 `region_or_school`：区统考是区名（如 `海淀`），学校卷是校名（如 `北京二中`），`district` 给出它所在的区。
目录中的每一条都在树里出现，**包括未处理的试卷**（`result` 为 `null`）。

## 4. 汇总对象

每一层的 `summary` 形状相同：

| 字段 | 说明 |
|---|---|
| `total` | 本层目录条目数 |
| `verified` / `needs_review` / `draft` | 有结果，按 `log.json` 的 `extraction.status` |
| `invalid` | 有结果目录，但无法读取或状态未知 |
| `unprocessed` | 有原卷附件，尚无结果 |
| `no_original` | 没有原卷附件（只保存了来源网页），尚无结果 |
| `processed` | 有结果的条目数 = verified + needs_review + draft + invalid |
| `verified_pct` | 完成率：verified / total，百分数保留一位小数 |
| `processed_pct` | processed / total |
| `questions` | 本层结果的小题（叶子节点）总数 |

顶层 `summary` 另有：

| 字段 | 说明 |
|---|---|
| `overall` | 全部条目的汇总，另加 `percent`：每个状态占目录总数的百分比 |
| `by_subject` / `by_year` / `by_kind` | 按学科、年份、考试类型的汇总 |
| `results` | `parsed/` 中的结果目录数、有 `paper.json` 的数目、进入树的数目、格式与状态计数 |
| `processing` | 有结果的卷数、有用时记录的卷数，以及这些卷的用时、模型调用、缓存命中与 token 合计（没有任何记录时为 `null`） |

## 5. 试卷节点

| 字段 | 说明 |
|---|---|
| `entry_key` | 目录条目键 `年份\|类型\|区县或学校\|学科\|变体`，等于结果的 `paper.id` |
| `title` | 目录标题 |
| `district` / `region_or_school` / `variant` | 区县、区县或学校、变体（无变体为 `null`） |
| `school` / `academic_year` / `exam_date` | 取自结果的 `paper`；未处理为 `null` |
| `status` | 第 4 节中的六个状态之一 |
| `catalog` | 目录信息：`sequence`（清单序号）、`question_count`（目录题数，未核时 `null`）、`count_status`、`count_basis`、`access`、`verification_note` |
| `sources` | 出处列表，见第 6 节 |
| `result` | 结果信息，未处理为 `null`，见第 7 节 |
| `review` | 复核信息，未处理为 `null` |
| `processing` | 处理信息，未处理为 `null` |

`review`：

| 字段 | 说明 |
|---|---|
| `needs_review_nodes` | 标了 `needs_review` 的节点数（题、小问、材料） |
| `human_queue` | 进入人工队列的题数；`log.json` 没有 `units`（旧结果）时为 `null` |
| `units` | `log.json` `units` 的汇总：`total`、`by_kind`、`by_status`、`by_tier`、`repaired`（返修过的单元数）、`audited`、`audit_miss`；没有 `units` 时为 `null` |
| `notes` | 备注条数：`paper`（全卷备注）、`nodes`（节点备注） |

`processing`：

| 字段 | 说明 |
|---|---|
| `tool` / `created_at` | 取自 `extraction`；旧结果可能没有 `created_at` |
| `timing_known` | 是否有完整的用时记录 |
| `started_at` / `finished_at` | 各次运行最早开始、最晚结束 |
| `wall_seconds` / `model_seconds` / `model_calls` / `cache_hits` / `prompt_tokens` / `cached_tokens` / `completion_tokens` | 各次运行之和；任何一次缺这一项就为 `null` |
| `models` | 用到的模型 |
| `runs` | `log.json` `processing.runs` 原样列出（只保留约定字段）；没有记录时为 `[]` |

用时来自管线写入 `log.json` 的 `processing.runs`（`kind`、`pipeline`、`prompt_version`、`started_at`、`finished_at`、`wall_seconds`、`model_calls`、`cache_hits`、`model_seconds`、`prompt_tokens`、`cached_tokens`、`completion_tokens`、`models`）。旧结果没有这个字段，索引里用时一律为 `null`，不做估算。

## 6. 出处 `sources`

一套卷可以有多个出处，先列网页，再按清单顺序列附件。

网页 `{"type": "page", "role", "url"}`，`role`：

- `primary`：目录的主来源页；
- `alternate`：目录 `source_urls` 中的其他页面（不是已下载附件的链接）；
- `catalog`：发现这套卷的目录列表页；
- 只保存了网页的条目，对应网页另有 `saved`：`file`、`bytes`、`sha256`、`status`。

附件 `{"type": "attachment", ...}`：

| 字段 | 说明 |
|---|---|
| `url` / `local_path` | 下载地址与清单中的本地路径（统一为 `/`）。本地文件不入库，这里只是清单记录 |
| `file_type` / `bytes` / `sha256` / `download_status` | 扩展名、大小、SHA-256、下载状态，均取自 `files.csv` |
| `copy` | 文件名中的 `copy-NN`（同一条目从不同来源下载到的副本），没有为 `null` |
| `duplicate_of` | 本条目中更早的、SHA-256 相同的附件路径（完全相同的重复下载） |
| `same_file_in` | 其他条目中也有同一 SHA-256 的附件（如源站把同一份文件挂在两个学科下） |
| `used_by_result` | 结果实际使用的文件：`source`（`source.file`）、`answer`（`source.answer_files`）或 `null`。先按路径比对，路径对不上时按 SHA-256 |

## 7. 结果 `result`

| 字段 | 说明 |
|---|---|
| `path` | 结果目录 |
| `format` | `paper.json` 的格式（`exam-questions/v2`，旧的单文件为 `exam-questions/v1`） |
| `content_digest` | 目录内容摘要：对目录内每个文件按路径排序，取 `<相对路径>\t<字节数>\t<git blob id>\n` 拼接后的 SHA-256。可用 `git ls-tree -r -l` 复算 |
| `files` / `bytes` | 目录内文件数与总字节数 |
| `source_file` / `answer_files` | 结果引用的原卷与答案文件（仓库相对路径） |
| `source_in_manifest` | `source_file` 是否是本条目在清单中的某个附件 |
| `page_count` | 原卷页数 |
| `questions` | `top_level`（顶层题数）、`leaf`（小题数）、`by_type`（小题按题型计数）、`with_answer` / `with_analysis`（自身或祖先有答案/解析的小题数）、`total_score`（每道顶层题都有分值或各小问都有分值时的总分，否则 `null`） |
| `materials` / `option_sets` | 共享材料数、共用选项组数 |
| `assets` | `count`（资源表中的配图数）、`bytes`（这些文件的总字节）、`missing`（登记了但文件不存在）、`unreferenced`（`assets/` 中未登记的文件） |
| `matches_catalog_count` | 顶层题数是否等于目录题数；目录题数未核时为 `null` |

结果目录无法读取时，`result` 只有 `path`、`format`、`content_digest`、`files`、`bytes` 和 `error`，状态为 `invalid`。

## 8. 异常 `anomalies`

| 字段 | 说明 |
|---|---|
| `incomplete_results` | 只有 `assets/` 等文件、没有 `paper.json` 的结果目录（不计入进度） |
| `unreadable_results` | 无法读取的结果 |
| `unmatched_results` | `paper.id` 对不上任何目录条目的结果；带 `copy_of_catalog_key` 提示去掉 `copy-NN` 后对应的条目 |
| `duplicate_results` | 多个结果目录对应同一条目；树中取状态最好的一个 |
| `inconsistent_metadata` | `paper.id`、`paper` 字段与目录层级互相矛盾 |
| `stray_files` | `parsed/` 下不在任何试卷目录里的文件 |
| `duplicate_catalog_keys` / `manifest_problems` | 清单自身的问题 |

## 9. 结果分支上的增量索引

`publish.py publish` 建立的结果分支上，`Index.json` 是这一批的增量，格式 `exam-library-index-delta/v2`：

| 字段 | 说明 |
|---|---|
| `generated_at` / `generated_from` / `pipeline` | 同全量索引 |
| `base` | `{"branch", "commit"}`：结果分支基于的提交 |
| `summary` | `added` / `updated` / `removed` / `incomplete` / `directories`，本批结果的 `status` 计数、`questions`、`processing` |
| `papers.added` / `papers.updated` | 试卷节点，形状与全量索引完全相同 |
| `papers.removed` | `{"entry_key", "path"}` |
| `incomplete` | 本批改动了、但没有 `paper.json` 的目录 |

`publish.py merge` 不再把增量“并入”旧的全量索引，而是从合并后的提交内容全量重建 v2 索引；同时核对增量：列出的目录必须恰好是分支改动的试卷目录，新增/更新的每卷的 `content_digest`、`status`、`entry_key` 必须与分支内容一致，否则拒绝合并。

## 10. 缩略示例

```json
{
  "format": "exam-library-index/v2",
  "generated_at": "2026-12-01T10:00:00+00:00",
  "generated_from": {"kind": "commit", "commit": "5607539e…", "tree": "ad32c68f…"},
  "pipeline": {"version": "pipeline-v2", "index_format": "pipeline/docs/INDEX_FORMAT.md", "…": "…"},
  "status_legend": {"verified": "已验收（完成）：逐题核对通过", "…": "…"},
  "summary": {
    "overall": {"total": 827, "verified": 110, "needs_review": 13, "draft": 43, "invalid": 0,
                "unprocessed": 580, "no_original": 81, "processed": 166,
                "verified_pct": 13.3, "processed_pct": 20.1, "questions": 6564,
                "percent": {"verified": 13.3, "needs_review": 1.6, "draft": 5.2, "invalid": 0.0,
                            "unprocessed": 70.1, "no_original": 9.8}},
    "by_subject": {"语文": {"total": 87, "…": "…"}, "…": "…"},
    "by_year": {"2026": {"…": "…"}, "2025": {"…": "…"}, "2024": {"…": "…"}},
    "by_kind": {"零模": {"…": "…"}, "一模": {"…": "…"}, "二模": {"…": "…"}, "三模": {"…": "…"}},
    "results": {"directories": 171, "with_paper_json": 166, "in_tree": 166,
                "formats": {"exam-questions/v2": 166}, "statuses": {"verified": 110, "draft": 43, "needs_review": 13}},
    "processing": {"papers_with_results": 166, "papers_with_timing": 0, "wall_seconds": null, "…": null}
  },
  "subjects": {
    "生物": {
      "summary": {"total": 70, "verified": 25, "draft": 39, "no_original": 6, "processed": 64, "…": "…"},
      "years": {
        "2025": {
          "summary": {"…": "…"},
          "kinds": {
            "一模": {
              "summary": {"…": "…"},
              "regions": {
                "东城": {
                  "district": "东城",
                  "summary": {"total": 1, "verified": 1, "needs_review": 0, "draft": 0, "invalid": 0,
                              "unprocessed": 0, "no_original": 0, "processed": 1,
                              "verified_pct": 100.0, "processed_pct": 100.0, "questions": 39},
                  "papers": [{
                    "entry_key": "2025|一模|东城|生物|",
                    "title": "2025北京东城区高三一模生物试题及答案",
                    "district": "东城", "region_or_school": "东城", "school": null, "variant": null,
                    "academic_year": "2024-2025", "exam_date": null,
                    "status": "verified",
                    "catalog": {"sequence": 361, "question_count": null, "count_status": "待核",
                                "count_basis": "…；未识别到可靠连续题号", "access": "公开目录；附件以原页面为准",
                                "verification_note": null},
                    "sources": [
                      {"type": "page", "role": "primary", "url": "https://www.gaokzx.com/gk/shitiku/138161.html"},
                      {"type": "page", "role": "alternate", "url": "https://www.zgkao.com/shitiku/79311.html"},
                      {"type": "page", "role": "catalog", "url": "https://www.gaokzx.com/gk/shitiku/153215.html"},
                      {"type": "attachment", "url": "https://cdn.gaokzx.com/…生物试题及答案.pdf",
                       "local_path": "raw/生物/2025/一模/biology-2025-mock1-dongcheng-copy-01.pdf",
                       "file_type": "pdf", "bytes": 3703787, "sha256": "f446b2c7…",
                       "download_status": "已下载", "copy": "copy-01", "duplicate_of": null,
                       "same_file_in": [], "used_by_result": "source"},
                      {"type": "attachment", "url": "https://cdn.zgkao.com/…生物（教师版）.pdf",
                       "local_path": "raw/生物/2025/一模/biology-2025-mock1-dongcheng-copy-02.pdf",
                       "file_type": "pdf", "bytes": 3016737, "sha256": "e7e68195…",
                       "download_status": "已保存（复用缓存）", "copy": "copy-02", "duplicate_of": null,
                       "same_file_in": [], "used_by_result": null}
                    ],
                    "result": {
                      "path": "parsed/生物/2025/一模/biology-2025-mock1-dongcheng-copy-01.pdf",
                      "format": "exam-questions/v2", "content_digest": "18b01c2f…", "files": 46, "bytes": 3116756,
                      "source_file": "raw/生物/2025/一模/biology-2025-mock1-dongcheng-copy-01.pdf",
                      "answer_files": [], "page_count": 15,
                      "questions": {"top_level": 21, "leaf": 39,
                                    "by_type": {"drawing": 2, "fill_blank": 18, "short_answer": 3, "single_choice": 16},
                                    "with_answer": 39, "with_analysis": 0, "total_score": 100},
                      "materials": 1, "option_sets": 0,
                      "assets": {"count": 23, "bytes": 3067084, "missing": 0, "unreferenced": 0},
                      "matches_catalog_count": null, "source_in_manifest": true
                    },
                    "review": {"needs_review_nodes": 0, "human_queue": null, "units": null,
                               "notes": {"paper": 12, "nodes": 0}},
                    "processing": {"tool": "PyMuPDF 210dpi 页图 + PP-OCRv5 文本层；…", "created_at": null,
                                   "timing_known": false, "started_at": null, "finished_at": null,
                                   "wall_seconds": null, "model_seconds": null, "model_calls": null,
                                   "cache_hits": null, "prompt_tokens": null, "cached_tokens": null,
                                   "completion_tokens": null, "models": null, "runs": []}
                  }]
                }
              }
            }
          }
        }
      }
    }
  },
  "anomalies": {
    "incomplete_results": [{"path": "parsed/化学/2026/一模/chemistry-2026-mock1-dongcheng.pdf", "files": 32, "bytes": 5022152}],
    "unreadable_results": [], "unmatched_results": [], "duplicate_results": {}, "inconsistent_metadata": [],
    "stray_files": [], "duplicate_catalog_keys": {}, "manifest_problems": []
  }
}
```

有用时记录的卷，`processing` 形如：

```json
{"tool": "pipeline-v2（…）", "created_at": "2026-12-01T08:02:00+00:00", "timing_known": true,
 "started_at": "2026-12-01T08:00:00+00:00", "finished_at": "2026-12-01T08:02:00+00:00",
 "wall_seconds": 120.5, "model_seconds": 330.25, "model_calls": 9, "cache_hits": 1,
 "prompt_tokens": 1500, "cached_tokens": 200, "completion_tokens": 350, "models": ["fast", "strong"],
 "runs": [{"kind": "extract", "…": "…"}, {"kind": "review", "…": "…"}]}
```
