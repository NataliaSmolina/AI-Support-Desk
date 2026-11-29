BEGIN;

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS public.kb_documents (
    source_file   TEXT PRIMARY KEY,
    doc_hash      TEXT NOT NULL,
    index_version TEXT NOT NULL,
    visibility    TEXT NOT NULL DEFAULT 'internal',
    indexed_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS public.kb_chunks (
    source_file  TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    headers      JSONB NOT NULL,
    text         TEXT NOT NULL,
    embedding    vector NOT NULL,
    visibility   TEXT NOT NULL DEFAULT 'internal',
    PRIMARY KEY (source_file, content_hash),
    CONSTRAINT fk_kb_chunks_document
        FOREIGN KEY (source_file)
        REFERENCES public.kb_documents(source_file)
        ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_kb_chunks_visibility
    ON public.kb_chunks (visibility);

COMMIT;
