-- Phase C, layer C2 (DECISIONS #181, design/GRANT_APP_DESIGN.md §15): enable
-- row-level security on the document vault (`documents`, `chunks`), scoped
-- to org_admin membership ONLY.
--
-- No support-grant path into content: Amber's answer #1 (#181) is explicit
-- that consented support access stays admin-tables-only, the same reach
-- Phase B already gave it, and must never become a second door into an
-- org's actual files. The predicate below is `app_is_member(...,
-- ARRAY['org_admin'])` alone — `app_active_support_grant()` is deliberately
-- NOT referenced anywhere in this file.
--
-- No FORCE ROW LEVEL SECURITY: app_runtime does not own `documents` or
-- `chunks` (the migration/privileged role does — confirmed against
-- app/db/migrate.py's ensure_runtime_role(): app_runtime is
-- `CREATE ROLE ... NOLOGIN` then `ALTER ROLE ... WITH LOGIN PASSWORD`, no
-- BYPASSRLS), so it is already correctly subject to RLS with no FORCE
-- needed. The privileged role still bypasses as table owner — the
-- intended backfill/recovery escape hatch, unchanged by this migration.
--
-- app_is_member() (migration 0005) is reused exactly as it was built for:
-- "SECURITY DEFINER so ... Phase C policies can call them without
-- recursing into org_memberships' own policy." Its EXECUTE grant to
-- app_runtime already exists (0005).
--
-- app_actor() is called directly in the policy expression below (not
-- wrapped in a SECURITY DEFINER function this time), so it runs as the
-- QUERYING role — app_runtime — not as app_is_member()'s owner. 0005
-- revoked EXECUTE on app_actor() from PUBLIC and never re-granted it to
-- app_runtime (every prior caller was a SECURITY DEFINER function calling
-- it internally, which runs as the function's owner regardless of the
-- caller's own grants). This migration grants it explicitly below — the
-- first layer that needs app_runtime to call app_actor() directly.
--
-- app_actor() (not app_current_user_id()) is deliberate: a connection with
-- no acting user set must fail CLOSED (app_is_member sees a NULL p_user,
-- matches no row, returns false -> zero rows), not raise.
-- app_current_user_id() raises on NULL, which would turn a missing
-- identity into a 500 instead of an empty, policy-correct result.

GRANT EXECUTE ON FUNCTION app_actor() TO app_runtime;

-- org_id is a tenant identity column, not an editable attribute: the RLS
-- policy below gates WHICH org's rows an org_admin can touch, but says
-- nothing about a row's org_id staying put once set. Without this guard, a
-- person who holds an active org_admin membership in BOTH org A and org B
-- could `UPDATE documents SET org_id = <B> WHERE org_id = <A>` — USING
-- passes (they administer A, the row's old org), WITH CHECK passes (they
-- administer B, the row's new org) — silently re-parenting a document (and
-- any chunk independently carrying the stale org_id) across tenants. This
-- mirrors trg_organizations_guard's (0005) refusal to let NEW.org_id <>
-- OLD.org_id on `organizations` itself; no equivalent existed yet for the
-- rows that carry org_id as a foreign tag rather than as their own PK.
-- SECURITY DEFINER (not invoker) so this can call app_system_job() —
-- app_runtime has no EXECUTE grant on that function (0005) — while still
-- reading the REAL connecting role via session_user inside app_system_job
-- itself (0005's own comment: "session_user (not current_user), because
-- inside SECURITY DEFINER functions current_user is the owner"), so this
-- doesn't accidentally let app_runtime's own privileges decide the
-- bypass — only a genuinely privileged login with a named system_job
-- reason can move a row's org_id, the same recovery escape hatch 0005
-- established elsewhere, never app_runtime itself.
CREATE FUNCTION trg_vault_org_id_immutable() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    IF NEW.org_id <> OLD.org_id AND app_system_job() IS NULL THEN
        RAISE EXCEPTION 'org_id cannot change once set' USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER documents_org_id_immutable BEFORE UPDATE ON documents
    FOR EACH ROW EXECUTE FUNCTION trg_vault_org_id_immutable();
CREATE TRIGGER chunks_org_id_immutable BEFORE UPDATE ON chunks
    FOR EACH ROW EXECUTE FUNCTION trg_vault_org_id_immutable();

ALTER TABLE documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE chunks ENABLE ROW LEVEL SECURITY;

-- FOR ALL: nothing in this layer needs an asymmetric read-vs-write rule —
-- an org_admin may read and write their own org's vault, full stop. A
-- future layer that needs read/write to diverge (e.g. a restricted-doc
-- view permission) gets its own, separate policy then, not a retrofit of
-- this one.
--
-- TO app_runtime (not left to default to PUBLIC): app_runtime is the only
-- non-bypassing login role that ever touches these tables today, but
-- leaving the policy's applicability implicit was flagged in review —
-- stated explicitly so a future NOLOGIN-promoted-to-LOGIN role without
-- BYPASSRLS doesn't silently inherit it.
CREATE POLICY documents_org_admin_only ON documents
    FOR ALL
    TO app_runtime
    USING (app_is_member(org_id, app_actor(), ARRAY['org_admin']))
    WITH CHECK (app_is_member(org_id, app_actor(), ARRAY['org_admin']));

CREATE POLICY chunks_org_admin_only ON chunks
    FOR ALL
    TO app_runtime
    USING (app_is_member(org_id, app_actor(), ARRAY['org_admin']))
    WITH CHECK (app_is_member(org_id, app_actor(), ARRAY['org_admin']));
