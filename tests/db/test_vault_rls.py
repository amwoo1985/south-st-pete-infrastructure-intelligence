"""Row-Level Security tests for migration 0008 (Phase C, layer C2 —
per-organization document vault; DECISIONS #181). Exercises the RLS
predicate directly as `app_runtime` (the login the deployed API uses),
the way `tests/db/test_tenancy.py` exercises 0005's trigger rules — not
through the API layer, since no org-scoped route exists yet (that is C3).

The predicate under test, `app_is_member(org_id, app_actor(),
ARRAY['org_admin'])`, is DELIBERATELY narrower than the 5-role membership
set elsewhere in this schema and does NOT OR in
`app_active_support_grant()`. Per DECISIONS #181 answers #1 and #3: an
active, legitimate `point_person` of the org gets no vault access, and a
platform admin with a live support grant on the org gets no vault access
either — both tested here as their own named cases, not inferred from
"not a member."
"""

from __future__ import annotations

import os
import secrets
import uuid

import psycopg
import pytest

from app.db import migrate
from app.db.connection import get_migration_connection
from tests.conftest import as_system_job


@pytest.fixture(scope="module")
def runtime_password():
    password = secrets.token_urlsafe(24)
    conn = get_migration_connection()
    try:
        migrate.ensure_runtime_role(conn, password)
    finally:
        conn.close()
    return password


@pytest.fixture
def vault_world(runtime_password):
    """Two orgs (A, B); A has an org_admin (admin_a) and a point_person
    (pp_a, active, legitimate, just the wrong role); a platform admin
    (support_pa) holds an active support_access_grant on A. One
    document+chunk row seeded in each org. Cleaned up afterwards.

    Setup uses the privileged role with a named system job for org/
    membership creation (the bootstrap/recovery path migration 0006
    added — no invitation needed), except the support grant and org A's
    document/chunk seed, which have no privileged bypass and must come
    from a REAL app_runtime session acting as admin_a (the only identity
    org A's own support_access_grants trigger, and this layer's new RLS
    policy, allow to write there)."""
    tag = uuid.uuid4().hex[:8]
    admin = as_system_job(get_migration_connection(), "test_vault_rls setup")
    people = {}
    with admin.cursor() as cur:
        for name, platform_admin in (
            ("pa1", True),
            ("support_pa", True),
            ("admin_a", False),
            ("pp_a", False),
        ):
            cur.execute(
                "INSERT INTO users (cognito_sub, email, is_platform_admin) VALUES (%s, %s, %s) RETURNING user_id",
                (f"sub-{name}-{tag}", f"{name}-{tag}@example.org", platform_admin),
            )
            people[name] = cur.fetchone()[0]

        cur.execute("SELECT set_config('app.user_id', %s, false)", (str(people["pa1"]),))
        org_ids = {}
        for label in ("org_a", "org_b"):
            cur.execute(
                "INSERT INTO organizations (legal_name) VALUES (%s) RETURNING org_id",
                (f"Vault RLS {label} {tag}",),
            )
            org_ids[label] = cur.fetchone()[0]

        # Bootstrap/recovery path (the privileged session's system job
        # bypasses the normal admin-grants-roles rule, migration 0006):
        # direct membership inserts, no invitation needed.
        cur.execute(
            "INSERT INTO org_memberships (org_id, user_id, role) VALUES (%s, %s, 'org_admin')",
            (org_ids["org_a"], people["admin_a"]),
        )
        cur.execute(
            "INSERT INTO org_memberships (org_id, user_id, role) VALUES (%s, %s, 'point_person')",
            (org_ids["org_a"], people["pp_a"]),
        )
        cur.execute("SELECT set_config('app.user_id', '', false)")
    admin.commit()

    opened = []

    def act_as(name):
        conn = psycopg.connect(
            host=os.environ.get("LOCAL_DB_HOST", "127.0.0.1"),
            port=os.environ.get("LOCAL_DB_PORT", "5432"),
            user=migrate.RUNTIME_ROLE,
            password=runtime_password,
            dbname=os.environ["LOCAL_DB_NAME"],
        )
        if name is not None:
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('app.user_id', %s, false)", (str(people[name]),))
            conn.commit()
        opened.append(conn)
        return conn

    # The support grant can only be created by org A's own org_admin
    # acting for real — trg_support_access_guard (migration 0005) has no
    # privileged bypass for INSERT.
    admin_a_conn = act_as("admin_a")
    with admin_a_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO support_access_grants (org_id, support_user_id, reason, expires_at) "
            "VALUES (%s, %s, 'rls test', now() + interval '3 days')",
            (org_ids["org_a"], people["support_pa"]),
        )
        # Seed org A's vault as admin_a — the only identity this layer's
        # new WITH CHECK allows.
        cur.execute(
            "INSERT INTO documents (org_id, file_hash, original_filename, content_type, status, uploaded_at) "
            "VALUES (%s, %s, 'a.txt', 'text/plain', 'completed', now()) RETURNING document_id",
            (org_ids["org_a"], f"hash-a-{tag}"),
        )
        doc_a = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO chunks (chunk_id, doc_type, chunk_text, content_hash, source_url, "
            "retrieval_timestamp, org_id, document_id) "
            "VALUES (%s, 'test_doc_type', 'org A secret text', 'h', 'https://example.org/a', now(), %s, %s)",
            (f"chunk-a-{tag}", org_ids["org_a"], doc_a),
        )
    admin_a_conn.commit()

    # Org B's seed goes through the privileged (table-owning) connection,
    # which bypasses RLS by ownership — no org_admin of B needed for this
    # fixture's purposes.
    with admin.cursor() as cur:
        cur.execute(
            "INSERT INTO documents (org_id, file_hash, original_filename, content_type, status, uploaded_at) "
            "VALUES (%s, %s, 'b.txt', 'text/plain', 'completed', now()) RETURNING document_id",
            (org_ids["org_b"], f"hash-b-{tag}"),
        )
        doc_b = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO chunks (chunk_id, doc_type, chunk_text, content_hash, source_url, "
            "retrieval_timestamp, org_id, document_id) "
            "VALUES (%s, 'test_doc_type', 'org B secret text', 'h', 'https://example.org/b', now(), %s, %s)",
            (f"chunk-b-{tag}", org_ids["org_b"], doc_b),
        )
    admin.commit()

    yield people, org_ids, act_as

    for conn in opened:
        conn.close()
    org_id_list = list(org_ids.values())
    user_id_list = list(people.values())
    with admin.cursor() as cur:
        cur.execute("DELETE FROM chunks WHERE org_id = ANY(%s)", (org_id_list,))
        cur.execute("DELETE FROM documents WHERE org_id = ANY(%s)", (org_id_list,))
        cur.execute("DELETE FROM support_access_grants WHERE org_id = ANY(%s)", (org_id_list,))
        cur.execute(
            "DELETE FROM audit_log WHERE org_id = ANY(%s) OR actor_user_id = ANY(%s)",
            (org_id_list, user_id_list),
        )
        cur.execute("DELETE FROM org_memberships WHERE org_id = ANY(%s)", (org_id_list,))
        cur.execute("DELETE FROM organizations WHERE org_id = ANY(%s)", (org_id_list,))
        cur.execute("DELETE FROM users WHERE user_id = ANY(%s)", (user_id_list,))
    admin.commit()
    admin.close()


def _counts(conn, org_id):
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM documents WHERE org_id = %s", (org_id,))
        docs = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM chunks WHERE org_id = %s", (org_id,))
        chunks = cur.fetchone()[0]
    conn.rollback()
    return docs, chunks


def _denied_insert(conn, org_id, tag):
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO documents (org_id, file_hash, original_filename, content_type, status, uploaded_at) "
                "VALUES (%s, %s, 'denied.txt', 'text/plain', 'completed', now())",
                (org_id, f"hash-denied-{tag}"),
            )
    conn.rollback()


def _denied_update(conn, org_id):
    """A regression that drops USING from the policy (or only its
    DELETE/UPDATE path) while leaving WITH CHECK intact would still pass
    every INSERT-only check above — review MED finding, closed here.
    Not changing org_id itself (that's the separate re-parenting case
    below): a plain content update on a row USING already hides matches
    ZERO rows, the same silent-exclusion semantics as a hidden DELETE —
    Postgres filters UPDATE's target set through USING same as SELECT,
    before WITH CHECK is ever evaluated on the (non-existent) match."""
    with conn.cursor() as cur:
        cur.execute("UPDATE documents SET status = 'failed' WHERE org_id = %s", (org_id,))
        assert cur.rowcount == 0, "UPDATE matched a row RLS should have hidden"
    conn.commit()


def _denied_delete(conn, org_id):
    with conn.cursor() as cur:
        cur.execute("DELETE FROM documents WHERE org_id = %s", (org_id,))
        assert cur.rowcount == 0, "DELETE matched a row RLS should have hidden"
    conn.commit()


def test_org_admin_sees_and_writes_own_org_rows(vault_world):
    people, org_ids, act_as = vault_world
    conn = act_as("admin_a")
    docs, chunks = _counts(conn, org_ids["org_a"])
    assert (docs, chunks) == (1, 1)

    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO documents (org_id, file_hash, original_filename, content_type, status, uploaded_at) "
            "VALUES (%s, %s, 'a2.txt', 'text/plain', 'completed', now())",
            (org_ids["org_a"], "hash-a2-" + uuid.uuid4().hex),
        )
    conn.commit()
    docs, _ = _counts(conn, org_ids["org_a"])
    assert docs == 2


def test_point_person_sees_nothing_and_cannot_write(vault_world):
    """DECISIONS #181 answer #3: an active, legitimate point_person of the
    org — just not org_admin — gets no vault access, on every write path:
    INSERT (raises), UPDATE and DELETE (both silently match zero rows,
    per Postgres's USING-filters-the-target-set-first semantics)."""
    people, org_ids, act_as = vault_world
    conn = act_as("pp_a")
    assert _counts(conn, org_ids["org_a"]) == (0, 0)
    _denied_insert(conn, org_ids["org_a"], "pp")
    _denied_update(conn, org_ids["org_a"])
    _denied_delete(conn, org_ids["org_a"])


def test_support_grant_does_not_reach_document_content(vault_world):
    """DECISIONS #181 answer #1: an active support_access_grant on the
    org gets no vault access — support never reaches document content,
    on read or on any write path."""
    people, org_ids, act_as = vault_world
    conn = act_as("support_pa")
    assert _counts(conn, org_ids["org_a"]) == (0, 0)
    _denied_insert(conn, org_ids["org_a"], "support")
    _denied_update(conn, org_ids["org_a"])
    _denied_delete(conn, org_ids["org_a"])


def test_org_admin_of_a_sees_nothing_from_org_b(vault_world):
    people, org_ids, act_as = vault_world
    conn = act_as("admin_a")
    assert _counts(conn, org_ids["org_b"]) == (0, 0)
    _denied_update(conn, org_ids["org_b"])
    _denied_delete(conn, org_ids["org_b"])


def test_unidentified_connection_sees_nothing_and_does_not_raise(vault_world):
    """A connection that never set app.user_id fails CLOSED (zero rows),
    not with an error — app_actor() returns NULL rather than raising,
    and app_is_member(org_id, NULL, ...) is simply false."""
    people, org_ids, act_as = vault_world
    conn = act_as(None)
    assert _counts(conn, org_ids["org_a"]) == (0, 0)


def test_dual_org_admin_cannot_reparent_a_document_across_orgs(runtime_password):
    """Review HIGH finding, closed: without a dedicated guard, RLS alone
    permits this. A person who is org_admin of BOTH org A and org B passes
    USING on A's row (administers A, the row's current org) AND WITH CHECK
    on the update (administers B, the row's proposed new org) — RLS has no
    opinion on whether org_id itself should be editable at all. The
    `documents_org_id_immutable`/`chunks_org_id_immutable` triggers
    (migration 0008) close this independently of the RLS policy: the
    BEFORE UPDATE trigger fires first and refuses ANY org_id change,
    regardless of which orgs the actor administers. Since 0010, app_runtime
    has no UPDATE on documents.org_id at all, so on documents the column
    grant refuses first; the trigger is still the guard on chunks, and on
    privileged sessions (tests/db/test_chunk_document_org.py covers both).

    Own minimal setup (not vault_world) — a single person who is
    genuinely org_admin of two REAL orgs, which vault_world's fixture
    deliberately never creates (it exists to prove admin_a of org A sees
    NOTHING in org B)."""
    tag = uuid.uuid4().hex[:8]
    admin = as_system_job(get_migration_connection(), "dual-admin reparent test")
    with admin.cursor() as cur:
        cur.execute(
            "INSERT INTO users (cognito_sub, email) VALUES (%s, %s) RETURNING user_id",
            (f"sub-dual-{tag}", f"dual-{tag}@example.org"),
        )
        user_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO users (cognito_sub, email) VALUES (%s, %s) RETURNING user_id",
            (f"sub-dual-granter-{tag}", f"dual-granter-{tag}@example.org"),
        )
        granter_id = cur.fetchone()[0]
        # trg_organizations_guard requires a named actor even on the
        # privileged path ("an org is always created by a named person") —
        # any real user works here, this one is as good as any.
        cur.execute("SELECT set_config('app.user_id', %s, false)", (str(user_id),))
        org_ids = {}
        for label in ("org_x", "org_y"):
            cur.execute("INSERT INTO organizations (legal_name) VALUES (%s) RETURNING org_id", (f"{label}-{tag}",))
            org_ids[label] = cur.fetchone()[0]
        # Both grants via the distinct granter (self-grant is refused even
        # on the privileged path — org_memberships_check).
        cur.execute("SELECT set_config('app.user_id', %s, false)", (str(granter_id),))
        for label in org_ids.values():
            cur.execute(
                "INSERT INTO org_memberships (org_id, user_id, role) VALUES (%s, %s, 'org_admin')",
                (label, user_id),
            )
        cur.execute("SELECT set_config('app.user_id', '', false)")
    admin.commit()

    conn = psycopg.connect(
        host=os.environ.get("LOCAL_DB_HOST", "127.0.0.1"),
        port=os.environ.get("LOCAL_DB_PORT", "5432"),
        user=migrate.RUNTIME_ROLE,
        password=runtime_password,
        dbname=os.environ["LOCAL_DB_NAME"],
    )
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT set_config('app.user_id', %s, false)", (str(user_id),))
            cur.execute(
                "INSERT INTO documents (org_id, file_hash, original_filename, content_type, status, uploaded_at) "
                "VALUES (%s, %s, 'x.txt', 'text/plain', 'completed', now())",
                (org_ids["org_x"], f"hash-dual-{tag}"),
            )
        conn.commit()

        # Since 0010, app_runtime has no UPDATE on documents.org_id at all,
        # so the column grant refuses before 0008's trigger is reached. The
        # trigger still guards chunks.org_id
        # (tests/db/test_chunk_document_org.py).
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="permission denied for table documents"):
            with conn.cursor() as cur:
                cur.execute("UPDATE documents SET org_id = %s WHERE org_id = %s", (org_ids["org_y"], org_ids["org_x"]))
        conn.rollback()

        # Still org_x's document, not moved — the attempt was fully refused.
        docs, _ = _counts(conn, org_ids["org_x"])
        assert docs == 1
        docs, _ = _counts(conn, org_ids["org_y"])
        assert docs == 0
    finally:
        conn.close()
        with admin.cursor() as cur:
            cur.execute("DELETE FROM documents WHERE org_id = ANY(%s)", (list(org_ids.values()),))
            cur.execute(
                "DELETE FROM audit_log WHERE org_id = ANY(%s) OR actor_user_id IN (%s, %s)",
                (list(org_ids.values()), user_id, granter_id),
            )
            cur.execute("DELETE FROM org_memberships WHERE org_id = ANY(%s)", (list(org_ids.values()),))
            cur.execute("DELETE FROM organizations WHERE org_id = ANY(%s)", (list(org_ids.values()),))
            cur.execute("DELETE FROM users WHERE user_id IN (%s, %s)", (user_id, granter_id))
        admin.commit()
        admin.close()
