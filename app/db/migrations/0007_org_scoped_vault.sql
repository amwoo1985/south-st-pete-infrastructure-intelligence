-- Phase C, layer C1 (DECISIONS #181, design/GRANT_APP_DESIGN.md §15): the
-- document vault becomes per-organization. Schema only — no RLS (C2), no
-- org-scoped routes (C3), no retrieval org-filtering (C4), no background-
-- task identity threading / upload idempotency re-keying (C5). Those
-- layers depend on this one and are what fix the app-level breakage this
-- migration causes on its own; see the commit/PR notes for exactly which
-- existing tests go red until they land.
--
-- Expected state: both tables EMPTY. 0003 moved the real civic-records
-- corpus into a schema app_runtime can't reach, and the #161 rollout
-- recorded 0 rows in prod on 2026-10-19 — but prod kept accepting uploads
-- on the shared-key route after that, and existing rows have no org to
-- backfill from. So this migration does NOT delete anything (#161:
-- nothing is deleted): if either table holds a row, it raises and the
-- runner rolls the whole migration back, untouched. Deal with those rows
-- first (assign them an org, or move them to `archive` the way 0003 did),
-- by an explicit decision, then re-run. (Whole-branch review M2;
-- DECISIONS #188.) Locally, tests/conftest.py's fixtures clean up after
-- themselves, so a dev database reaches this point empty.
--
-- Locked first so no upload can commit between the count and the ALTERs
-- below (the old api stays live during `up`); this waits at most the
-- runner's lock_timeout, then fails with nothing changed.

LOCK TABLE chunks, document_uploads IN ACCESS EXCLUSIVE MODE;

DO $$
DECLARE
    n_chunks BIGINT;
    n_uploads BIGINT;
BEGIN
    SELECT count(*) INTO n_chunks FROM chunks;
    SELECT count(*) INTO n_uploads FROM document_uploads;
    IF n_chunks > 0 OR n_uploads > 0 THEN
        RAISE EXCEPTION
            '0007 refuses to run: chunks has % row(s), document_uploads has % row(s). '
            'They have no org to assign and would be lost. Nothing was changed; '
            'resolve those rows by an explicit decision first (DECISIONS #188).',
            n_chunks, n_uploads;
    END IF;
END
$$;

-- ---------------------------------------------------------------------------
-- document_uploads -> documents: one row per ORG's uploaded file, not one
-- row per file content hash shared across every org. The old bare
-- file_hash PRIMARY KEY would silently link two different orgs' identical
-- uploads into the same ledger row (§2/§15) — a cross-tenant leak through
-- an id, not through a missing WHERE clause. A surrogate document_id
-- becomes the real identity; file_hash drops to a plain NOT NULL column
-- and moves into a (org_id, file_hash) UNIQUE pair instead, so the same
-- bytes under two different orgs are two different documents.
-- ---------------------------------------------------------------------------

ALTER TABLE document_uploads RENAME TO documents;

-- The PRIMARY KEY constraint keeps its pre-rename name — PostgreSQL does
-- not rename constraints when the owning table is renamed.
ALTER TABLE documents DROP CONSTRAINT document_uploads_pkey;

-- The table is empty (the guard above), so adding a NOT NULL column with
-- no default is safe here — there is nothing to backfill.
ALTER TABLE documents ADD COLUMN document_id UUID NOT NULL DEFAULT gen_random_uuid();
ALTER TABLE documents ADD PRIMARY KEY (document_id);

ALTER TABLE documents ADD COLUMN org_id UUID NOT NULL REFERENCES organizations (org_id);

-- file_hash was implicitly NOT NULL as the old PRIMARY KEY, and dropping
-- that constraint above does not clear the flag — but stating it again
-- explicitly here means this migration's correctness doesn't quietly rest
-- on that implementation detail of how DROP CONSTRAINT behaves. A no-op
-- if the implicit flag did survive, same effect either way.
ALTER TABLE documents ALTER COLUMN file_hash SET NOT NULL;

ALTER TABLE documents ADD CONSTRAINT documents_org_id_file_hash_key UNIQUE (org_id, file_hash);

-- ---------------------------------------------------------------------------
-- chunks gains the same org scoping, plus a real FK to the document it
-- came from (chunks had no document_id of any kind before this). The
-- table is empty (the guard above), so these NOT NULL columns need no
-- backfill either.
-- ---------------------------------------------------------------------------

ALTER TABLE chunks ADD COLUMN org_id UUID NOT NULL REFERENCES organizations (org_id);
ALTER TABLE chunks ADD COLUMN document_id UUID NOT NULL REFERENCES documents (document_id);

-- ---------------------------------------------------------------------------
-- Grants.
-- ---------------------------------------------------------------------------

-- PostgreSQL privileges are tied to the table's OID, not its name, so
-- app_runtime's existing row-level grant on document_uploads (0002,
-- restated explicitly by 0003) survives ALTER TABLE ... RENAME TO
-- unchanged. Restated here anyway, for the same reason 0003 gave for its
-- own restatement: the grant shouldn't depend on which migration happened
-- to create the table. Confirmed against tests/db/test_migrate.py's
-- test_every_table_grants_runtime_role_row_access, which checks every
-- public table's actual privileges, not just the ones a migration
-- explicitly re-grants.
GRANT SELECT, INSERT, UPDATE, DELETE ON documents TO app_runtime;

-- chunks has always been granted at the table level (0002/0003), not per
-- column, so app_runtime's existing SELECT/INSERT/UPDATE/DELETE already
-- covers the two new columns automatically — there is no column-level
-- grant left stale here, and nothing additional to state.

-- No RLS on either table here — that is layer C2 (#181).
