-- Phase C follow-up (whole-branch review L1, DECISIONS #190): a chunk's
-- document must belong to the chunk's own org.
--
-- 0007 gave chunks.document_id a single-column FK, which checks only that
-- the document exists SOMEWHERE. FK checks run as the table owner and so
-- ignore RLS, which made that FK an existence oracle: as org A's admin,
-- inserting a chunk that points at org B's document_id succeeded, while a
-- random id failed. That told A that B's id is real, and attached A's row
-- to B's document (which would then block B from deleting it).
--
-- The composite FK below matches on (document_id, org_id): another org's
-- document and a nonexistent one now fail identically, with the same
-- constraint and message. No app path changes; the app always passes a
-- matching pair.
--
-- The same oracle also ran through documents' own primary key: app_runtime
-- could INSERT a document with a document_id of its choosing (or UPDATE
-- one to it), and a duplicate-key error meant "another org has this id".
-- The column grants at the end close that: the database always picks
-- document_id, and app_runtime can never write it.
--
-- Remaining, NOT closed here (DECISIONS #190): chunks' primary key is
-- chunk_id alone, and chunk_id is computed from (org_id, file, position),
-- so a probe that knows another org's id and holds a candidate file can
-- test whether that org uploaded it.

-- Preflight: a chunk already filed under another org's document would
-- make the FK below fail with a raw error that prints both ids. Refuse
-- with a clear message instead; nothing changes. (0007 refuses to run over
-- existing rows and the app always writes matching pairs, so this should
-- never fire.)
DO $$
DECLARE
    n BIGINT;
BEGIN
    SELECT count(*) INTO n FROM chunks c JOIN documents d USING (document_id) WHERE c.org_id <> d.org_id;
    IF n > 0 THEN
        RAISE EXCEPTION '0010 refuses to run: % chunk(s) are filed under another org''s document. Nothing was changed (DECISIONS #190).', n;
    END IF;
END
$$;

-- A composite FK needs a unique target. document_id alone is already the
-- PK, so this adds no new uniqueness rule, just the pair to point at.
ALTER TABLE documents ADD CONSTRAINT documents_document_id_org_id_key UNIQUE (document_id, org_id);

ALTER TABLE chunks DROP CONSTRAINT chunks_document_id_fkey;
ALTER TABLE chunks ADD CONSTRAINT chunks_document_org_fkey
    FOREIGN KEY (document_id, org_id) REFERENCES documents (document_id, org_id);

-- A chunk never moves to another document. The FK above already stops a
-- move across orgs; this stops a move within an org too, the same way
-- 0008 froze org_id (same system-job escape hatch, never app_runtime).
-- No app path updates document_id: the pipeline's upsert leaves it out of
-- its SET list on purpose (app/embeddings/pipeline.py).
CREATE FUNCTION trg_chunks_document_id_immutable() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    IF NEW.document_id <> OLD.document_id AND app_system_job() IS NULL THEN
        RAISE EXCEPTION 'document_id cannot change once set' USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER chunks_document_id_immutable BEFORE UPDATE ON chunks
    FOR EACH ROW EXECUTE FUNCTION trg_chunks_document_id_immutable();

-- documents.document_id is chosen by the database (gen_random_uuid()) and
-- never written by app_runtime. Column grants list exactly what the app's
-- upsert and status updates write (app/api/documents.py); SELECT and
-- DELETE stay table-level. A column added to documents later gets NO
-- app_runtime INSERT/UPDATE until a migration grants it explicitly.
REVOKE INSERT, UPDATE ON documents FROM app_runtime;
GRANT INSERT (org_id, file_hash, original_filename, content_type, status, failure_reason,
              chunk_count, uploaded_at, completed_at) ON documents TO app_runtime;
GRANT UPDATE (original_filename, content_type, status, failure_reason, chunk_count, completed_at)
    ON documents TO app_runtime;
