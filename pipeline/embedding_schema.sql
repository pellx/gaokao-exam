-- PostgreSQL 15+ with the pgvector extension.
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS papers (
    id BIGSERIAL PRIMARY KEY,
    catalog_id TEXT NOT NULL,
    source_path TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    year INTEGER,
    kind TEXT,
    subject TEXT,
    district TEXT,
    school TEXT,
    source_sha256 TEXT,
    extraction_status TEXT NOT NULL,
    raw JSONB NOT NULL
);

CREATE TABLE IF NOT EXISTS questions (
    id BIGSERIAL PRIMARY KEY,
    paper_id BIGINT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    question_path TEXT NOT NULL,
    parent_path TEXT,
    label TEXT,
    question_type TEXT,
    is_leaf BOOLEAN NOT NULL,
    stem JSONB NOT NULL,
    options JSONB,
    answer JSONB,
    score NUMERIC,
    pages JSONB,
    content_hash TEXT NOT NULL,
    UNIQUE (paper_id, question_path)
);

CREATE TABLE IF NOT EXISTS materials (
    id BIGSERIAL PRIMARY KEY,
    paper_id BIGINT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    material_key TEXT NOT NULL,
    content TEXT NOT NULL,
    pages JSONB,
    content_hash TEXT NOT NULL,
    UNIQUE (paper_id, material_key)
);

CREATE TABLE IF NOT EXISTS question_materials (
    question_id BIGINT NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    material_id BIGINT NOT NULL REFERENCES materials(id) ON DELETE CASCADE,
    display_order INTEGER NOT NULL,
    role TEXT,
    PRIMARY KEY (question_id, material_id)
);

CREATE TABLE IF NOT EXISTS assets (
    id BIGSERIAL PRIMARY KEY,
    paper_id BIGINT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    asset_key TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    kind TEXT,
    sha256 TEXT NOT NULL,
    page INTEGER,
    bbox JSONB,
    width INTEGER,
    height INTEGER,
    UNIQUE (paper_id, asset_key),
    UNIQUE (paper_id, sha256)
);

CREATE TABLE IF NOT EXISTS question_assets (
    question_id BIGINT NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    asset_id BIGINT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    display_order INTEGER NOT NULL,
    role TEXT,
    PRIMARY KEY (question_id, asset_id)
);

CREATE TABLE IF NOT EXISTS embedding_failures (
    id BIGSERIAL PRIMARY KEY,
    question_id BIGINT REFERENCES questions(id) ON DELETE CASCADE,
    model_name TEXT NOT NULL,
    model_revision TEXT NOT NULL,
    input_hash TEXT,
    error TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1,
    last_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS embeddings (
    id BIGSERIAL PRIMARY KEY,
    question_id BIGINT NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    model_name TEXT NOT NULL,
    model_revision TEXT NOT NULL,
    task TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    dimensions INTEGER NOT NULL,
    vector vector(1024) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (question_id, model_name, model_revision, task, input_hash)
);

CREATE INDEX IF NOT EXISTS questions_subject_idx ON papers(subject, year, kind, district);
CREATE INDEX IF NOT EXISTS questions_leaf_idx ON questions(paper_id, is_leaf);
CREATE INDEX IF NOT EXISTS question_materials_question_idx ON question_materials(question_id, display_order);
CREATE INDEX IF NOT EXISTS question_assets_question_idx ON question_assets(question_id, display_order);
CREATE INDEX IF NOT EXISTS embeddings_vector_idx ON embeddings
    USING hnsw (vector vector_cosine_ops);
