"""Import a small parsed corpus and generate real Jina retrieval vectors."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

from embedding_pipeline import iter_records


def model_revision(model_path: Path) -> str:
    h = hashlib.sha256()
    with (model_path / "model.safetensors").open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()[:16]


def import_sample(root: Path, papers_limit: int, model_path: Path, batch_size: int) -> dict[str, int]:
    import psycopg
    from pgvector.psycopg import register_vector
    from embedding_pipeline import EmbeddingProvider

    paper_paths = sorted((root / "parsed" / "生物").glob("**/paper.json"))[:papers_limit]
    selected = {p.relative_to(root).as_posix() for p in paper_paths}
    records = [r for r in iter_records(root, "生物", None, False) if r.source_path in selected]
    leaves = [r for r in records if r.is_leaf]
    if not leaves:
        raise RuntimeError("没有找到可生成向量的叶子题")
    url = os.environ.get("DATABASE_URL", "postgresql:///gaokao_exam?host=/var/run/postgresql")
    revision = model_revision(model_path)
    provider = EmbeddingProvider(str(model_path), revision)
    vectors: list[list[float]] = []
    for offset in range(0, len(leaves), batch_size):
        vectors.extend(provider.encode([r.retrieval_text for r in leaves[offset:offset + batch_size]]))
    with psycopg.connect(url) as conn:
        register_vector(conn)
        with conn.cursor() as cur:
            paper_ids: dict[str, int] = {}
            for source_path in sorted(selected):
                paper = json.loads((root / source_path).read_text(encoding="utf-8"))
                meta = paper.get("paper") or {}
                source = paper.get("source") or {}
                cur.execute("""
                    INSERT INTO papers (catalog_id, source_path, title, year, kind, subject,
                        district, school, source_sha256, extraction_status, raw)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (source_path) DO UPDATE SET title=EXCLUDED.title,
                        year=EXCLUDED.year, kind=EXCLUDED.kind, subject=EXCLUDED.subject,
                        district=EXCLUDED.district, extraction_status=EXCLUDED.extraction_status,
                        raw=EXCLUDED.raw
                    RETURNING id
                """, (meta.get("id"), source_path, meta.get("title", source_path), meta.get("year"),
                      meta.get("kind"), meta.get("subject"), meta.get("district"), meta.get("school"),
                      source.get("sha256"), (paper.get("extraction") or {}).get("status", "draft"),
                      json.dumps(paper, ensure_ascii=False)))
                paper_ids[source_path] = cur.fetchone()[0]
            question_ids: dict[tuple[str, str], int] = {}
            for record in records:
                cur.execute("""
                    INSERT INTO questions (paper_id, question_path, parent_path, label,
                        question_type, is_leaf, stem, options, answer, score, pages, content_hash)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,NULL,%s,%s,%s)
                    ON CONFLICT (paper_id, question_path) DO UPDATE SET stem=EXCLUDED.stem,
                        options=EXCLUDED.options, score=EXCLUDED.score, pages=EXCLUDED.pages,
                        content_hash=EXCLUDED.content_hash
                    RETURNING id
                """, (paper_ids[record.source_path], record.question_path, record.parent_path,
                      record.label, record.question_type, record.is_leaf, json.dumps(record.stem, ensure_ascii=False),
                      json.dumps(record.options, ensure_ascii=False), record.score,
                      json.dumps(record.pages, ensure_ascii=False), record.content_hash))
                question_ids[(record.source_path, record.question_path)] = cur.fetchone()[0]
            for record, vector in zip(leaves, vectors):
                cur.execute("""
                    INSERT INTO embeddings (question_id, model_name, model_revision, task,
                        input_hash, dimensions, vector)
                    VALUES (%s,%s,%s,'retrieval',%s,%s,%s)
                    ON CONFLICT (question_id, model_name, model_revision, task, input_hash)
                    DO NOTHING
                """, (question_ids[(record.source_path, record.question_path)],
                      "jina-embeddings-v5-omni-small", revision, record.content_hash,
                      len(vector), vector))
        conn.commit()
    return {"papers": len(selected), "questions": len(records), "leaves": len(leaves), "vectors": len(vectors)}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).parents[1])
    parser.add_argument("--papers", type=int, default=5)
    parser.add_argument("--model", type=Path, default=Path("models/jina-embeddings-v5-omni-small"))
    parser.add_argument("--batch-size", type=int, default=4)
    args = parser.parse_args()
    print(json.dumps(import_sample(args.root, args.papers, args.model, args.batch_size), ensure_ascii=False))


if __name__ == "__main__":
    main()
