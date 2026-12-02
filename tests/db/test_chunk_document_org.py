"""Migration 0010 (whole-branch review L1, DECISIONS #190): a chunk's
document must belong to the chunk's own org, and a chunk never moves to
another document. Migration 0011 (MED-2, #192): chunk_id is unique per
org, not across orgs. Run on real app_runtime logins, so RLS is on and only
the constraint itself can be what refuses."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import psycopg
import pytest

from app.db.schema import CHUNK_COLUMNS


def _chunk(org_id, document_id, chunk_id=None, text="t", content_hash="h"):
    v = {
        "chunk_id": chunk_id or "l1-" + uuid.uuid4().hex[:20], "doc_type": "uploaded_document",
        "org_id": org_id, "document_id": document_id, "chunk_text": text, "content_hash": content_hash,
        "section_label": None, "source_url": "upload://x", "published_date": None,
        "retrieval_timestamp": datetime.now(timezone.utc), "start_seconds": None, "end_seconds": None,
        "embedding": None, "embedding_model": None, "embedded_at": None,
    }
    return v["chunk_id"], tuple(v[c] for c in CHUNK_COLUMNS)


_INSERT = f"INSERT INTO chunks ({', '.join(CHUNK_COLUMNS)}) VALUES ({', '.join(['%s'] * len(CHUNK_COLUMNS))})"


def _insert_error(conn, org_id, document_id):
    """Inserts a chunk and returns the error it raised (rolled back)."""
    _, row = _chunk(org_id, document_id)
    try:
        with conn.cursor() as cur:
            cur.execute(_INSERT, row)
    except psycopg.Error as exc:
        conn.rollback()
        return exc
    conn.rollback()
    pytest.fail("insert was accepted")


def test_another_orgs_document_id_fails_exactly_like_a_nonexistent_one(tenant, other_tenant):
    # The oracle the review found: as A's admin only, B's real document_id
    # used to be accepted while a random id was refused.
    conn = tenant.runtime_connection()
    try:
        foreign = _insert_error(conn, tenant.org_id, other_tenant.document_id)
        missing = _insert_error(conn, tenant.org_id, str(uuid.uuid4()))
    finally:
        conn.close()
    for exc in (foreign, missing):
        assert isinstance(exc, psycopg.errors.ForeignKeyViolation)
        assert exc.diag.constraint_name == "chunks_document_org_fkey"
    # Everything the caller can see must match, DETAIL included, so a future
    # change that starts echoing key values gets caught.
    assert foreign.diag.sqlstate == missing.diag.sqlstate
    assert foreign.diag.message_primary == missing.diag.message_primary
    assert foreign.diag.message_detail == missing.diag.message_detail


@pytest.mark.parametrize("statement", ["insert", "update"])
def test_app_runtime_can_never_choose_a_document_id(tenant, other_tenant, statement):
    # The same oracle through documents' own primary key (review MED-1):
    # writing another org's real document_id used to fail as a duplicate
    # key while a random one succeeded. Now app_runtime can't write the
    # column at all, so both are refused identically.
    conn = tenant.runtime_connection()
    errors = []
    try:
        for candidate in (other_tenant.document_id, str(uuid.uuid4())):
            try:
                with conn.cursor() as cur:
                    if statement == "insert":
                        cur.execute(
                            "INSERT INTO documents (document_id, org_id, file_hash, original_filename, "
                            "content_type, status, uploaded_at) "
                            "VALUES (%s, %s, %s, 'f.txt', 'text/plain', 'completed', now())",
                            (candidate, tenant.org_id, "pk-" + uuid.uuid4().hex),
                        )
                    else:
                        cur.execute(
                            "UPDATE documents SET document_id = %s WHERE document_id = %s",
                            (candidate, tenant.document_id),
                        )
            except psycopg.Error as exc:
                errors.append(exc)
            else:
                pytest.fail(f"{statement} with a chosen document_id was accepted")
            finally:
                conn.rollback()
    finally:
        conn.close()
    foreign, missing = errors
    for exc in errors:
        assert isinstance(exc, psycopg.errors.InsufficientPrivilege)
    assert foreign.diag.message_primary == missing.diag.message_primary


def test_dual_org_admin_cannot_file_a_chunk_under_the_other_orgs_document(tenant, other_tenant):
    # RLS lets this person write in both orgs, so only the FK stops the mix.
    other_tenant.grant(tenant.principal, "org_admin")
    conn = tenant.runtime_connection()
    try:
        exc = _insert_error(conn, tenant.org_id, other_tenant.document_id)
    finally:
        conn.close()
    assert isinstance(exc, psycopg.errors.ForeignKeyViolation)


def test_matching_org_and_document_is_accepted(tenant):
    # Positive control: the constraint isn't refusing everything.
    conn = tenant.runtime_connection()
    try:
        _, row = _chunk(tenant.org_id, tenant.document_id)
        with conn.cursor() as cur:
            cur.execute(_INSERT, row)
        conn.commit()
    finally:
        conn.close()


def test_a_chunk_cannot_move_to_another_document_even_within_its_org(tenant):
    # A second document in the same org: the FK would allow this move, so
    # only the immutability trigger can be what refuses it.
    # (The database picks document_id; app_runtime can't, #190.)
    with tenant.conn.cursor() as cur:
        cur.execute(
            "INSERT INTO documents (org_id, file_hash, original_filename, content_type, status, uploaded_at) "
            "VALUES (%s, %s, 'second.txt', 'text/plain', 'completed', now()) RETURNING document_id",
            (tenant.org_id, "l1-" + uuid.uuid4().hex),
        )
        second_doc = str(cur.fetchone()[0])
    tenant.conn.commit()

    conn = tenant.runtime_connection()
    try:
        chunk_id, row = _chunk(tenant.org_id, tenant.document_id)
        with conn.cursor() as cur:
            cur.execute(_INSERT, row)
        conn.commit()
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="document_id cannot change"):
            with conn.cursor() as cur:
                cur.execute("UPDATE chunks SET document_id = %s WHERE chunk_id = %s", (second_doc, chunk_id))
        conn.rollback()
    finally:
        conn.close()

    # The recovery escape hatch still works: a privileged session running a
    # named system job may move it (same rule as 0008's org_id trigger).
    from app.db.connection import get_migration_connection
    from tests.conftest import as_system_job

    priv = as_system_job(get_migration_connection(), "test: move a chunk")
    try:
        with priv.cursor() as cur:
            cur.execute("UPDATE chunks SET document_id = %s WHERE chunk_id = %s", (second_doc, chunk_id))
            assert cur.rowcount == 1
        priv.commit()
    finally:
        priv.close()


def test_dual_org_admin_cannot_move_a_chunk_to_the_other_org(tenant, other_tenant):
    # 0008's org_id trigger, still the guard on chunks (the documents side
    # is now refused by 0010's column grants first). It fires BEFORE the
    # composite FK is checked, so the trigger's own message is what shows.
    other_tenant.grant(tenant.principal, "org_admin")
    conn = tenant.runtime_connection()
    try:
        chunk_id, row = _chunk(tenant.org_id, tenant.document_id)
        with conn.cursor() as cur:
            cur.execute(_INSERT, row)
        conn.commit()
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="org_id cannot change"):
            with conn.cursor() as cur:
                # org_id alone: changing document_id too would trip 0010's
                # trigger first (triggers fire in name order).
                cur.execute("UPDATE chunks SET org_id = %s WHERE chunk_id = %s", (other_tenant.org_id, chunk_id))
        conn.rollback()
    finally:
        conn.close()


def test_documents_org_id_trigger_still_guards_privileged_sessions(tenant, other_tenant):
    # 0008's documents trigger is no longer reachable by app_runtime (0010's
    # column grants refuse first), so it's tested where it still matters: a
    # privileged session must name a system job to move a document's org.
    from app.db.connection import get_migration_connection
    from tests.conftest import as_system_job

    priv = get_migration_connection()
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="org_id cannot change"):
            with priv.cursor() as cur:
                cur.execute(
                    "UPDATE documents SET org_id = %s WHERE document_id = %s",
                    (other_tenant.org_id, tenant.document_id),
                )
        priv.rollback()

        # With a named system job it's allowed (rolled back: the fixtures
        # expect the document to stay in its own org for teardown).
        as_system_job(priv, "test: move a document")
        with priv.cursor() as cur:
            cur.execute(
                "UPDATE documents SET org_id = %s WHERE document_id = %s",
                (other_tenant.org_id, tenant.document_id),
            )
            assert cur.rowcount == 1
        priv.rollback()
    finally:
        priv.close()


# --- 0011: chunks' primary key is (org_id, chunk_id) (MED-2, #192) -----------


def _commit_chunk(t):
    """Commits a chunk in t's org as t's own admin; returns its chunk_id."""
    chunk_id, row = _chunk(t.org_id, t.document_id, text="owner's text", content_hash="owner-hash")
    conn = t.runtime_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(_INSERT, row)
        conn.commit()
    finally:
        conn.close()
    return chunk_id


@pytest.mark.parametrize("sql", ["insert", "upsert"])
def test_another_orgs_chunk_id_is_just_a_free_id(tenant, other_tenant, sql):
    # The oracle: A's admin writes B's real chunk_id under A's own org. It
    # used to fail (duplicate key; through the upsert, an RLS error on B's
    # row) while a random id succeeded. Now both succeed identically, and
    # B's row is untouched.
    from app.embeddings.pipeline import _INSERT_SQL

    statement = _INSERT if sql == "insert" else _INSERT_SQL
    b_chunk = _commit_chunk(other_tenant)
    conn = tenant.runtime_connection()
    try:
        for candidate in (b_chunk, "free-" + uuid.uuid4().hex):
            _, row = _chunk(tenant.org_id, tenant.document_id, chunk_id=candidate)
            with conn.cursor() as cur:
                cur.execute(statement, row)
                assert cur.rowcount == 1
            conn.rollback()
    finally:
        conn.close()

    with other_tenant.conn.cursor() as cur:
        cur.execute(
            "SELECT org_id, document_id, chunk_text, content_hash FROM chunks WHERE chunk_id = %s", (b_chunk,)
        )
        # A's rows carry "t"/"h"; B's own values prove A never wrote B's row.
        assert cur.fetchall() == [
            (uuid.UUID(other_tenant.org_id), uuid.UUID(other_tenant.document_id), "owner's text", "owner-hash")
        ]


def test_chunk_id_is_still_unique_within_an_org(tenant):
    # Positive control: the key still bites inside one org.
    a_chunk = _commit_chunk(tenant)
    conn = tenant.runtime_connection()
    try:
        _, row = _chunk(tenant.org_id, tenant.document_id, chunk_id=a_chunk)
        with pytest.raises(psycopg.errors.UniqueViolation):
            with conn.cursor() as cur:
                cur.execute(_INSERT, row)
        conn.rollback()
    finally:
        conn.close()
