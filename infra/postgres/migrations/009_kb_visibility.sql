BEGIN;

ALTER TABLE public.kb_documents
    ADD COLUMN IF NOT EXISTS visibility TEXT NOT NULL DEFAULT 'internal';

ALTER TABLE public.kb_chunks
    ADD COLUMN IF NOT EXISTS visibility TEXT NOT NULL DEFAULT 'internal';

CREATE INDEX IF NOT EXISTS idx_kb_chunks_visibility
    ON public.kb_chunks (visibility);

COMMIT;
