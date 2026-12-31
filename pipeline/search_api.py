"""Small HTTP API for confirmed question searches.

Run with ``uvicorn pipeline.search_api:app`` from ``main``.  Database access is
created per request and configured through ``DATABASE_URL``.
"""
from __future__ import annotations

import os
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

try:
    from .embedding_pipeline import EmbeddingProvider, parse_query
except ImportError:
    from embedding_pipeline import EmbeddingProvider, parse_query

app = FastAPI(title="Gaokao Exam Question Search", version="0.1.0")
_provider: EmbeddingProvider | None = None
PROJECT_ROOT = os.environ.get("PROJECT_ROOT", "/opt/gaokao-exam")


class ParseRequest(BaseModel):
    raw_text: str = Field(min_length=1, max_length=500)


class ExecuteRequest(BaseModel):
    query: dict[str, Any]
    limit: int = Field(default=10, ge=1, le=50)


def connection():
    try:
        import psycopg
        from pgvector.psycopg import register_vector
    except ImportError as exc:
        raise HTTPException(503, "服务器缺少 psycopg") from exc
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise HTTPException(503, "未设置 DATABASE_URL")
    conn = psycopg.connect(url)
    register_vector(conn)
    return conn


def embedding_provider() -> EmbeddingProvider:
    global _provider
    if _provider is None:
        model_path = os.environ.get("MODEL_PATH", "/opt/gaokao-exam/models/jina-embeddings-v5-omni-small")
        _provider = EmbeddingProvider(model_path)
    return _provider


@app.get("/health")
def health() -> dict[str, str]:
    try:
        with connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        return {"status": "ok"}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, f"数据库不可用: {exc}") from exc


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(os.path.join(PROJECT_ROOT, "index.html"), media_type="text/html")


@app.get("/search_ui.js", include_in_schema=False)
def search_ui() -> FileResponse:
    return FileResponse(os.path.join(PROJECT_ROOT, "search_ui.js"), media_type="application/javascript")


@app.post("/search/parse")
def parse(request: ParseRequest) -> dict[str, Any]:
    return parse_query(request.raw_text)


@app.post("/search/execute")
def execute(request: ExecuteRequest) -> dict[str, Any]:
    query = request.query
    filters = query.get("filters") or {}
    topic = str((query.get("intent") or {}).get("topic") or "").strip()
    params: list[Any] = []
    clauses = ["q.is_leaf = TRUE", "p.extraction_status <> 'invalid'"]
    for field in ("subject", "year", "kind", "district", "school"):
        if filters.get(field) is not None:
            clauses.append(f"p.{field} = %s")
            params.append(filters[field])
    # Candidate filtering is intentionally parameterized.  Semantic ranking is
    # applied after this narrow query, so the query model runs only once.
    sql = f"""
        SELECT q.id, q.question_path, q.stem, q.pages, p.title, p.source_path,
               p.catalog_id, p.subject, p.year, p.kind, p.district
               , 1 - (e.vector <=> %s::vector) AS similarity
        FROM questions q JOIN papers p ON p.id = q.paper_id
        JOIN embeddings e ON e.question_id = q.id AND e.task = 'retrieval'
        WHERE {' AND '.join(clauses)}
        ORDER BY e.vector <=> %s::vector
        LIMIT 500
    """
    try:
        provider = embedding_provider()
        query_vector = provider.encode([topic or "题目"])[0]
        with connection() as conn, conn.cursor() as cur:
            cur.execute(sql, [query_vector, *params, query_vector])
            rows = cur.fetchall()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, f"搜索失败: {exc}") from exc
    # A small first version keeps ranking deterministic and delegates cosine
    # ranking to PostgreSQL once embeddings exist.
    del query_vector
    results = [{"question_path": r[1], "stem": r[2], "pages": r[3], "title": r[4],
                "source_path": r[5], "catalog_id": r[6], "subject": r[7],
                "year": r[8], "kind": r[9], "district": r[10], "similarity": float(r[11])} for r in rows]
    return {"raw_text": query.get("raw_text"), "results": results[:request.limit], "candidate_count": len(rows)}
