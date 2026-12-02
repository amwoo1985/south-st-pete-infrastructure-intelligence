-- Whole-branch review MED-2 (DECISIONS #192): chunks' primary key becomes
-- (org_id, chunk_id).
--
-- With chunk_id alone as the key, uniqueness was checked across every org,
-- and that check ignores RLS. chunk_id is computed from (org_id, file,
-- position), so a probe with direct SQL that knew another org's org_id and
-- held a candidate file could compute that org's chunk ids, insert one under
-- its own org, and read a duplicate-key error (or, through the upsert, an
-- RLS error on the conflicting row) as "that org uploaded this file".
-- Scoped to the org, another org's chunk_id is just a free id here: the
-- insert succeeds exactly like a fresh one would.
--
-- Can't fail on existing rows: unique chunk_id implies unique
-- (org_id, chunk_id). Nothing references chunks' primary key.
--
-- 0009's chunks_org_id_idx is now redundant (the new key leads with org_id)
-- but is left in place; dropping it is a separate decision.

ALTER TABLE chunks DROP CONSTRAINT chunks_pkey;
ALTER TABLE chunks ADD CONSTRAINT chunks_pkey PRIMARY KEY (org_id, chunk_id);
