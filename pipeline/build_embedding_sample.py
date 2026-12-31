"""Export a small, reproducible question corpus for embedding validation.

This stage never fabricates vectors. Pass --embed only after installing the
official model runtime and its dependencies.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any, Iterable


def flatten(question: dict[str, Any], prefix: str = "") -> Iterable[tuple[str, dict[str, Any], str | None]]:
    label = str(question.get("label") or question.get("id") or "")
    path = f"{prefix}/{label}" if prefix else label
    yield path, question, prefix or None
    for part in question.get("parts") or []:
        yield from flatten(part, path)


def text_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(text_value(item) for item in value if not isinstance(item, dict) or "asset" not in item)
    return ""


def load_records(root: Path, subject: str, limit: int) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for paper_path in sorted((root / "parsed" / subject).glob("**/paper.json")):
        paper = json.loads(paper_path.read_text(encoding="utf-8"))
        meta = paper["paper"]
        rel = paper_path.relative_to(root).as_posix()
        for path, question, parent in flatten({"parts": paper.get("questions", [])}):
            if path == "" or path.startswith("/"):
                continue
            stem = text_value(question.get("stem"))
            if not stem:
                continue
            payload = {
                "source_path": rel,
                "catalog_id": meta.get("id"),
                "paper": {k: meta.get(k) for k in ("title", "year", "kind", "subject", "district")},
                "question_path": path,
                "parent_path": parent,
                "label": question.get("label"),
                "type": question.get("type"),
                "stem": stem,
                "options": question.get("options"),
                "score": question.get("score"),
                "pages": question.get("pages"),
            }
            payload["content_hash"] = hashlib.sha256(
                json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()
            records.append(payload)
            if len(records) >= limit:
                return records
    return records


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).parents[1])
    parser.add_argument("--subject", default="生物")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--output", type=Path, default=Path("state/embedding-sample.jsonl"))
    parser.add_argument("--embed", action="store_true", help="reserved for the model-backed stage")
    args = parser.parse_args()
    if args.embed:
        raise SystemExit("Embedding runtime is not configured yet. Export the sample first.")
    records = load_records(args.root, args.subject, args.limit)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(json.dumps({"subject": args.subject, "records": len(records), "output": str(args.output)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
