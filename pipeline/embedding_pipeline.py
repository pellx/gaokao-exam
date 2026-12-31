"""Question ingestion, retrieval text construction, and query parsing.

The module deliberately keeps the corpus side effect free.  It can export records
for PostgreSQL or be used by tests without a database or an embedding runtime.
When a model is requested, a missing runtime is reported instead of creating a
placeholder vector.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Iterable, Iterator

MODEL_NAME = "jina-embeddings-v5-omni-small"


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return " ".join(_text(v) for v in value if not (isinstance(v, dict) and "asset" in v))
    if isinstance(value, dict):
        if "asset" in value:
            return ""
        return " ".join(_text(v) for k, v in value.items() if k not in {"answer", "analysis"})
    return ""


def _assets(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        if isinstance(value.get("asset"), str):
            yield value["asset"]
        for child in value.values():
            yield from _assets(child)
    elif isinstance(value, list):
        for child in value:
            yield from _assets(child)


def _walk(node: dict[str, Any], path: str = "", parents: tuple[dict[str, Any], ...] = ()) -> Iterator[tuple[dict[str, Any], str, str | None, tuple[dict[str, Any], ...]]]:
    label = str(node.get("label") or node.get("id") or "")
    current = f"{path}/{label}" if path else label
    parent = path or None
    yield node, current, parent, parents
    for part in node.get("parts") or []:
        yield from _walk(part, current, parents + (node,))


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass
class QuestionRecord:
    source_path: str
    catalog_id: str | None
    paper: dict[str, Any]
    question_path: str
    parent_path: str | None
    label: str
    question_type: str | None
    is_leaf: bool
    stem: str
    options: Any
    score: Any
    pages: Any
    materials: list[str]
    assets: list[str]
    content_hash: str
    retrieval_text: str
    warnings: list[str]


def _record(paper: dict[str, Any], source_path: str, node: dict[str, Any], path: str,
            parent: str | None, ancestors: tuple[dict[str, Any], ...], root: Path) -> QuestionRecord:
    meta = paper.get("paper") or {}
    stem = _text(node.get("stem"))
    material_ids = [str(x) for x in (node.get("materials") or []) if isinstance(x, (str, int))]
    # Composite parents carry the passage shared by their leaf parts.
    for parent_node in ancestors:
        for value in parent_node.get("materials") or []:
            value = str(value)
            if value not in material_ids:
                material_ids.append(value)
    material_text = []
    all_materials = paper.get("materials") or {}
    for key in material_ids:
        material = all_materials.get(key, {}) if isinstance(all_materials, dict) else {}
        content = _text(material.get("content") if isinstance(material, dict) else material)
        if content:
            material_text.append(content)
    assets = list(dict.fromkeys(_assets(node.get("stem"))))
    for parent_node in ancestors:
        assets.extend(a for a in _assets(parent_node.get("stem")) if a not in assets)
    assets += [a for a in _assets(node.get("materials")) if a not in assets]
    available = paper.get("assets") or {}
    warnings = [f"asset_missing:{key}" for key in assets if key not in available]
    context = [_text(parent_node.get("stem")) for parent_node in ancestors]
    opts = _text(node.get("options"))
    fields = [meta.get(k) for k in ("subject", "year", "kind", "district", "school" )]
    retrieval = "\n".join(str(x) for x in fields if x not in (None, ""))
    retrieval += "\n" + "\n".join(x for x in context + material_text + [stem, opts] if x)
    identity = {"source_path": source_path, "question_path": path, "retrieval_text": retrieval,
                "options": node.get("options"), "materials": material_ids, "assets": assets}
    return QuestionRecord(source_path, meta.get("id"), {k: meta.get(k) for k in ("title", "year", "kind", "subject", "district", "school")},
                          path, parent, str(node.get("label") or ""), node.get("type"),
                          not bool(node.get("parts")), stem, node.get("options"), node.get("score"), node.get("pages"),
                          material_ids, assets, _hash(identity), retrieval, warnings)


def iter_records(root: Path, subject: str = "生物", limit: int | None = None, leaves_only: bool = False) -> Iterator[QuestionRecord]:
    count = 0
    for paper_path in sorted((root / "parsed" / subject).glob("**/paper.json")):
        try:
            paper = json.loads(paper_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for node, path, parent, ancestors in _walk_questions(paper.get("questions") or []):
            record = _record(paper, paper_path.relative_to(root).as_posix(), node, path, parent, ancestors, root)
            if record.stem and (not leaves_only or record.is_leaf):
                yield record
                count += 1
                if limit is not None and count >= limit:
                    return


def _walk_questions(questions: list[dict[str, Any]]) -> Iterator[tuple[dict[str, Any], str, str | None, tuple[dict[str, Any], ...]]]:
    for question in questions:
        yield from _walk(question)


def export_jsonl(root: Path, output: Path, subject: str = "生物", limit: int = 20) -> dict[str, Any]:
    records = list(iter_records(root, subject, limit, leaves_only=True))
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(asdict(record), ensure_ascii=False) + "\n")
    return {"subject": subject, "records": len(records), "output": str(output)}


_KIND_ALIASES = {"一模": "一模", "一轮": "一模", "二模": "二模", "三模": "三模", "零模": "零模", "真题": "真题"}
_SUBJECTS = ("语文", "数学", "英语", "物理", "化学", "生物", "政治", "历史", "地理")


def parse_query(raw_text: str) -> dict[str, Any]:
    """Parse only deterministic filters.  The caller must confirm this object."""
    text = raw_text.strip()
    filters: dict[str, Any] = {}
    warnings: list[str] = []
    number = re.search(r"找\s*(\d+)\s*道", text)
    if number:
        filters["limit"] = int(number.group(1))
    else:
        filters["limit"] = 1 if "一道" in text or "一题" in text else 10
    for subject in _SUBJECTS:
        if subject in text:
            filters["subject"] = subject
            break
    for alias, kind in _KIND_ALIASES.items():
        if alias in text:
            filters["kind"] = kind
            break
    year = re.search(r"(?<!\d)(20\d{2})(?!\d)", text)
    if year:
        filters["year"] = int(year.group(1))
    districts = "东城 西城 朝阳 海淀 丰台 石景山 通州 顺义 昌平 大兴 房山 门头沟 怀柔 平谷 密云 延庆 燕山".split()
    for district in districts:
        if district in text:
            filters["district"] = district
            break
    if "衣膜" in text:
        warnings.append("可能想表达‘一模’，请确认后再搜索")
    topic = re.sub(r"^找\s*(?:\d+\s*)?(?:一道|一题|题目|题)?", "", text)
    topic = re.sub(r"(生物|语文|数学|英语|物理|化学|政治|历史|地理|一模|二模|三模|零模|真题|20\d{2}|里|中|的|考|题)", " ", topic)
    topic = re.sub(r"\s+", " ", topic).strip(" ，,。")
    return {"raw_text": raw_text, "intent": {"type": "question_search", "topic": topic},
            "filters": filters, "exclude": {}, "preferences": {}, "warnings": warnings}


def search_records(records: Iterable[QuestionRecord], query: dict[str, Any]) -> list[dict[str, Any]]:
    """Run the confirmed structured part of a query without issuing a model call.

    This is also the reference behavior for the SQL candidate filter.  A database
    adapter can replace the iteration while keeping the same hard-condition rules.
    """
    filters = query.get("filters") or {}
    topic = str((query.get("intent") or {}).get("topic") or "").strip()
    terms = [term for term in re.split(r"\s+", topic) if term]
    scored: list[tuple[int, QuestionRecord]] = []
    for record in records:
        paper = record.paper
        if any(filters.get(key) is not None and paper.get(key) != filters[key]
               for key in ("subject", "year", "kind", "district", "school")):
            continue
        haystack = record.retrieval_text
        score = sum(1 for term in terms if term in haystack)
        if terms and score == 0:
            continue
        scored.append((score, record))
    scored.sort(key=lambda item: (-item[0], item[1].source_path, item[1].question_path))
    limit = int(filters.get("limit") or 10)
    return [{"source_path": r.source_path, "catalog_id": r.catalog_id, "question_path": r.question_path,
             "title": r.paper.get("title"), "stem": r.stem, "pages": r.pages,
             "assets": r.assets, "score": score, "warnings": r.warnings}
            for score, r in scored[:limit]]


class EmbeddingProvider:
    def __init__(self, model_name: str = MODEL_NAME, revision: str = "unknown") -> None:
        self.model_name, self.revision = model_name, revision
        try:
            from sentence_transformers import SentenceTransformer  # type: ignore
        except ImportError as exc:
            raise RuntimeError("缺少 sentence-transformers，不能生成真实向量。请先安装模型运行时。") from exc
        # The official Jina checkpoint uses custom model code and task adapters.
        self._model = SentenceTransformer(model_name, trust_remote_code=True)

    def encode(self, texts: list[str]) -> list[list[float]]:
        vectors = self._model.encode(texts, task="retrieval", normalize_embeddings=True)
        return vectors.tolist()


def main() -> None:
    parser = argparse.ArgumentParser(description="Export leaf questions for embedding ingestion")
    parser.add_argument("--root", type=Path, default=Path(__file__).parents[1])
    parser.add_argument("--subject", default="生物")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--output", type=Path, default=Path("state/embedding-sample.jsonl"))
    parser.add_argument("--embed", action="store_true")
    args = parser.parse_args()
    result = export_jsonl(args.root, args.output, args.subject, args.limit)
    if args.embed:
        raise SystemExit("已导出文本。生成向量需显式配置模型运行时和数据库写入器，未写入假向量。")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
