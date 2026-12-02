"""Schema tests for migration 0007 (Phase C, layer C1 — per-organization
document vault; DECISIONS #181). Exercises the migration itself against a
real local Postgres, and the constraints it adds, through the privileged
role (tests.conftest.as_system_job) rather than through the API — there is
no app-level org-scoping yet (RLS is C2, routes are C3, retrieval
filtering is C4, upload idempotency re-keying is C5).

Scope, deliberately narrow: this file proves the SCHEMA is correct
(migration applies cleanly, org_id/document_id are really required and
really FK-checked, the UNIQUE(org_id, file_hash) pair behaves as
designed). It does not touch app/api/documents.py, app/embeddings/
pipeline.py, or app/chunking/uploaded_document.py's own test suite — all
three are expected to be broken by this migration until later layers
thread org_id through them (see this layer's commit/PR notes for the full
list of now-red tests).
"""

from __future__ import annotations

import secrets
import uuid

import psycopg
import pytest

from app.db import migrate
from app.db.connection import get_migration_connection
from tests.conftest import as_system_job


# --- migration-runner check: 0007 applies cleanly on top of 0006 -----------


@pytest.fixture
def scratch_db_env(monkeypatch):
    """A throwaway database, migrated only through 0006, so 0007 can be
    applied and checked in isolation — mirrors tests/db/test_migrate.py's
    own scratch_db_env fixture (same pattern, not imported, to keep this
    file independent of that one's internals)."""
    name = "migrate_test_0007_" + secrets.token_hex(4)
    admin = get_migration_connection()
    admin.autocommit = True
    try:
        admin.execute(psycopg.sql.SQL("CREATE DATABASE {}").format(psycopg.sql.Identifier(name)))
        monkeypatch.setenv("LOCAL_DB_NAME", name)
        yield name
    finally:
        admin.execute(psycopg.sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(psycopg.sql.Identifier(name)))
        admin.close()


@pytest.mark.parametrize("table", ["document_uploads", "chunks"])
def test_migration_0007_refuses_to_run_over_existing_rows(scratch_db_env, table):
    # Whole-branch review M2 / DECISIONS #188: a pre-0007 row has no org to
    # assign, so 0007 must stop, not silently delete it (#161: nothing is
    # deleted), and leave the database exactly as it was.
    all_migrations = migrate.load_migrations()
    through_0006 = [m for m in all_migrations if m.version <= "0006_org_invitations"]
    through_0007 = [m for m in all_migrations if m.version <= "0007_org_scoped_vault"]
    conn = get_migration_connection()
    try:
        migrate.up(conn, through_0006)
        with conn.cursor() as cur:
            if table == "document_uploads":
                cur.execute(
                    "INSERT INTO document_uploads (file_hash, original_filename, content_type, status, uploaded_at) "
                    "VALUES ('h', 'f.txt', 'text/plain', 'completed', now())"
                )
            else:
                cur.execute(
                    "INSERT INTO chunks (chunk_id, doc_type, chunk_text, content_hash, source_url, retrieval_timestamp) "
                    "VALUES ('c', 'uploaded_document', 't', 'h', 'upload://h', now())"
                )
        conn.commit()

        expected = (
            r"0007 refuses to run: chunks has 0 row\(s\), document_uploads has 1 row\(s\)"
            if table == "document_uploads"
            else r"0007 refuses to run: chunks has 1 row\(s\), document_uploads has 0 row\(s\)"
        )
        with pytest.raises(migrate.MigrationError, match=expected):
            migrate.up(conn, through_0007)

        with conn.cursor() as cur:
            cur.execute(f"SELECT count(*) FROM {table}")
            assert cur.fetchone()[0] == 1, "the row must survive"
            cur.execute("SELECT to_regclass('public.document_uploads'), to_regclass('public.documents')")
            assert cur.fetchone() == ("document_uploads", None), "0007 must have rolled back entirely"
            cur.execute("SELECT count(*) FROM schema_migrations WHERE version = '0007_org_scoped_vault'")
            assert cur.fetchone()[0] == 0
        conn.rollback()
    finally:
        conn.close()


def test_migration_0007_applies_cleanly_on_top_of_0006(scratch_db_env):
    all_migrations = migrate.load_migrations()
    through_0006 = [m for m in all_migrations if m.version <= "0006_org_invitations"]
    through_0007 = [m for m in all_migrations if m.version <= "0007_org_scoped_vault"]
    conn = get_migration_connection()
    try:
        migrate.up(conn, through_0006)
        assert migrate.up(conn, through_0007) == ["0007_org_scoped_vault"]

        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.document_uploads')")
            assert cur.fetchone()[0] is None, "document_uploads should no longer exist after the rename"
            cur.execute("SELECT to_regclass('public.documents')")
            assert cur.fetchone()[0] is not None

            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'documents'"
            )
            doc_columns = {row[0] for row in cur.fetchall()}
            assert {"document_id", "org_id", "file_hash"} <= doc_columns

            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'chunks'"
            )
            chunk_columns = {row[0] for row in cur.fetchall()}
            assert {"org_id", "document_id"} <= chunk_columns
        conn.rollback()
    finally:
        conn.close()


# --- constraint checks against the already-migrated session DB ------------


@pytest.fixture
def two_orgs():
    """Two real organizations (plus the one user row needed to create
    them), via the privileged role with a named system job — the only way
    to insert into `organizations` without a live Cognito-backed
    Principal (DECISIONS #166). Cleaned up afterwards."""
    tag = uuid.uuid4().hex[:8]
    conn = as_system_job(get_migration_connection(), "test_org_scoped_vault setup")
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (cognito_sub, email) VALUES (%s, %s) RETURNING user_id",
            (f"sub-vault-{tag}", f"vault-{tag}@example.org"),
        )
        user_id = cur.fetchone()[0]
        cur.execute("SELECT set_config('app.user_id', %s, false)", (str(user_id),))
        org_ids = []
        for n in range(2):
            cur.execute(
                "INSERT INTO organizations (legal_name) VALUES (%s) RETURNING org_id",
                (f"Vault Org {tag}-{n}",),
            )
            org_ids.append(cur.fetchone()[0])
    conn.commit()

    yield conn, org_ids[0], org_ids[1]

    with conn.cursor() as cur:
        cur.execute("DELETE FROM chunks WHERE org_id = ANY(%s)", (org_ids,))
        cur.execute("DELETE FROM documents WHERE org_id = ANY(%s)", (org_ids,))
        # audit_log rows (org.create, written by the database itself when
        # the organizations above were inserted) reference org_id with no
        # cascade — same ordering test_tenancy.py's own teardown uses.
        cur.execute("DELETE FROM audit_log WHERE org_id = ANY(%s) OR actor_user_id = %s", (org_ids, user_id))
        cur.execute("DELETE FROM organizations WHERE org_id = ANY(%s)", (org_ids,))
        cur.execute("DELETE FROM users WHERE user_id = %s", (user_id,))
    conn.commit()
    conn.close()


def _insert_document(conn, *, org_id, file_hash, filename="x.txt"):
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO documents (org_id, file_hash, original_filename, content_type, status, uploaded_at) "
            "VALUES (%s, %s, %s, 'text/plain', 'processing', now()) RETURNING document_id",
            (org_id, file_hash, filename),
        )
        document_id = cur.fetchone()[0]
    conn.commit()
    return document_id


def _insert_chunk(conn, *, org_id, document_id, chunk_id=None):
    chunk_id = chunk_id or uuid.uuid4().hex
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO chunks (chunk_id, doc_type, chunk_text, content_hash, source_url, "
            "retrieval_timestamp, org_id, document_id) "
            "VALUES (%s, 'test_doc_type', 'text', 'hash', 'https://example.org', now(), %s, %s)",
            (chunk_id, org_id, document_id),
        )
    conn.commit()
    return chunk_id


def test_document_requires_valid_org_id(two_orgs):
    conn, org_a, _ = two_orgs
    file_hash = "h-" + uuid.uuid4().hex

    with pytest.raises(psycopg.errors.NotNullViolation):
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO documents (org_id, file_hash, original_filename, content_type, status, uploaded_at) "
                "VALUES (NULL, %s, 'x.txt', 'text/plain', 'processing', now())",
                (file_hash,),
            )
    conn.rollback()

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO documents (org_id, file_hash, original_filename, content_type, status, uploaded_at) "
                "VALUES (%s, %s, 'x.txt', 'text/plain', 'processing', now())",
                (str(uuid.uuid4()), file_hash),
            )
    conn.rollback()

    # A real org_id works.
    document_id = _insert_document(conn, org_id=org_a, file_hash=file_hash)
    assert document_id is not None


def test_chunk_requires_valid_org_id_and_document_id(two_orgs):
    conn, org_a, _ = two_orgs
    document_id = _insert_document(conn, org_id=org_a, file_hash="h-" + uuid.uuid4().hex)

    with pytest.raises(psycopg.errors.NotNullViolation):
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO chunks (chunk_id, doc_type, chunk_text, content_hash, source_url, "
                "retrieval_timestamp, org_id, document_id) "
                "VALUES (%s, 'test_doc_type', 'text', 'hash', 'https://example.org', now(), NULL, %s)",
                (uuid.uuid4().hex, document_id),
            )
    conn.rollback()

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO chunks (chunk_id, doc_type, chunk_text, content_hash, source_url, "
                "retrieval_timestamp, org_id, document_id) "
                "VALUES (%s, 'test_doc_type', 'text', 'hash', 'https://example.org', now(), %s, %s)",
                (uuid.uuid4().hex, str(uuid.uuid4()), document_id),
            )
    conn.rollback()

    # A real (org_id, document_id) pair works.
    chunk_id = _insert_chunk(conn, org_id=org_a, document_id=document_id)
    assert chunk_id is not None


def test_unique_org_id_file_hash_allows_same_hash_across_orgs_but_not_within_one(two_orgs):
    conn, org_a, org_b = two_orgs
    file_hash = "shared-" + uuid.uuid4().hex

    # Same file, two different orgs: both succeed, as two separate
    # documents — the whole point of moving off the old bare file_hash
    # PRIMARY KEY (§2/§15).
    doc_a = _insert_document(conn, org_id=org_a, file_hash=file_hash)
    doc_b = _insert_document(conn, org_id=org_b, file_hash=file_hash)
    assert doc_a != doc_b

    # Same org, same hash again: rejected — a true duplicate.
    with pytest.raises(psycopg.errors.UniqueViolation):
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO documents (org_id, file_hash, original_filename, content_type, status, uploaded_at) "
                "VALUES (%s, %s, 'dup.txt', 'text/plain', 'processing', now())",
                (org_a, file_hash),
            )
    conn.rollback()
