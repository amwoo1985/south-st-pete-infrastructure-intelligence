"""Tests for POST /orgs/{org_id}/documents/upload's hash-based idempotency pre-check
(app/api/documents.py) — the four branches: completed (short-circuit, no
reprocessing), failed (retry-eligible), processing (retry-eligible), and
no existing row (fresh upload). The actual parse/chunk/embed work
(`_process_upload_background`) is mocked out for every test here — these
tests are about the pre-check/upsert decision and response shape, not
the chunker or the embeddings pipeline (covered separately by
tests/chunking/test_uploaded_document.py and the existing embeddings
pipeline tests). This also means no real OpenAI call happens even though
FastAPI's TestClient runs BackgroundTasks synchronously within the
request cycle (DECISIONS #72/#90's mocking discipline).

Every test runs as the `tenant` fixture's real org_admin (tests/conftest.py,
wired in by tests/api/conftest.py), so ledger rows land in that tenant's
org and its teardown removes them — no per-test cleanup needed.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest


def _url(tenant) -> str:
    return f"/orgs/{tenant.org_id}/documents/upload"


def _insert_upload_row(tenant, file_hash: str, status: str, **overrides) -> None:
    with tenant.conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO documents
                (org_id, file_hash, original_filename, content_type, status,
                 failure_reason, chunk_count, uploaded_at, completed_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                tenant.org_id,
                file_hash,
                overrides.get("original_filename", "preexisting.txt"),
                overrides.get("content_type", "text/plain"),
                status,
                overrides.get("failure_reason"),
                overrides.get("chunk_count"),
                overrides.get("uploaded_at", datetime.now(timezone.utc)),
                overrides.get("completed_at"),
            ),
        )
    tenant.conn.commit()


def _upload_audit_rows(tenant, file_hash: str) -> list[dict]:
    with tenant._admin.cursor() as cur:
        cur.execute(
            "SELECT actor_user_id, detail FROM audit_log WHERE action = 'doc.upload' AND org_id = %s "
            "AND detail->>'file_hash' = %s ORDER BY audit_id",
            (tenant.org_id, file_hash),
        )
        rows = cur.fetchall()
    tenant._admin.commit()
    assert all(actor == tenant.principal.user_id for actor, _ in rows)
    return [detail for _, detail in rows]


@pytest.fixture
def mock_background(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr("app.api.documents._process_upload_background", mock)
    return mock


def test_new_upload_returns_202_and_schedules_processing(client, tenant, mock_background):
    content = b"Hello, this is a brand-new upload with no prior history."
    file_hash = hashlib.sha256(content).hexdigest()
    resp = client.post(
        _url(tenant),
        files={"file": ("new_upload.txt", content, "text/plain")},
    )
    assert resp.status_code == 202
    body = resp.json()
    assert body["file_hash"] == file_hash
    assert body["status"] == "processing"
    assert body["chunk_count"] is None
    assert body["completed_at"] is None
    assert body["previous_failure_reason"] is None

    mock_background.assert_called_once()
    (
        called_org,
        called_principal,
        called_document_id,
        called_hash,
        called_bytes,
        called_filename,
        called_kind,
    ) = mock_background.call_args[0]
    # C3's identity threading (review HIGH-2): the background task gets
    # the already-verified org_admin and this org, not a bare file_hash.
    assert str(called_org) == tenant.org_id
    assert called_principal == tenant.principal
    assert called_document_id is not None
    assert called_hash == file_hash
    assert called_bytes == content
    assert called_filename == "new_upload.txt"
    assert called_kind == "txt"

    [audit] = _upload_audit_rows(tenant, file_hash)
    assert audit["document_id"] == str(called_document_id)
    assert audit["org_id"] == tenant.org_id
    assert audit["status"] == "processing"


def test_completed_upload_short_circuits_with_200_and_no_reprocessing(client, tenant, mock_background):
    content = b"This document was already fully processed before."
    file_hash = hashlib.sha256(content).hexdigest()
    _insert_upload_row(
        tenant,
        file_hash,
        status="completed",
        original_filename="already_done.txt",
        chunk_count=3,
        completed_at=datetime.now(timezone.utc),
    )
    resp = client.post(
        _url(tenant),
        files={"file": ("already_done.txt", content, "text/plain")},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["file_hash"] == file_hash
    assert body["status"] == "completed"
    assert body["chunk_count"] == 3
    assert body["completed_at"] is not None

    # The actual idempotency-on-hash contract: no reprocessing, no
    # new embed calls scheduled at all.
    mock_background.assert_not_called()
    # Still an upload attempt by a named person — audited, same shape.
    [audit] = _upload_audit_rows(tenant, file_hash)
    assert audit["status"] == "completed"
    assert audit["org_id"] == tenant.org_id


def test_failed_upload_is_retried_and_failure_reason_cleared(client, tenant, mock_background):
    content = b"This document failed to process on a previous attempt."
    file_hash = hashlib.sha256(content).hexdigest()
    _insert_upload_row(
        tenant,
        file_hash,
        status="failed",
        original_filename="broke_last_time.txt",
        failure_reason="RuntimeError: something broke",
    )
    resp = client.post(
        _url(tenant),
        files={"file": ("broke_last_time.txt", content, "text/plain")},
    )
    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "processing"
    # api-review pre-commit finding (DECISIONS #114): the prior
    # failure_reason must reach the response, not just get cleared
    # silently in the DB — otherwise a user retrying a permanently-
    # broken file never learns why.
    assert body["previous_failure_reason"] == "RuntimeError: something broke"

    mock_background.assert_called_once()

    with tenant.conn.cursor() as cur:
        cur.execute(
            "SELECT status, failure_reason FROM documents WHERE org_id = %s AND file_hash = %s",
            (tenant.org_id, file_hash),
        )
        status, failure_reason = cur.fetchone()
    tenant.conn.commit()
    assert status == "processing"
    assert failure_reason is None  # cleared on retry, never left stale


def test_stuck_processing_upload_is_treated_as_retry_eligible(client, tenant, mock_background):
    # Self-healing case: a background task that died mid-flight (process
    # restart, OOM) leaves a row stuck at 'processing' forever with no
    # separate stale-row-recovery sweep for this one-shot job shape (see
    # app/api/documents.py's module docstring) — the next identical-hash
    # upload attempt is what recovers it.
    content = b"This document's background task apparently died mid-flight."
    file_hash = hashlib.sha256(content).hexdigest()
    _insert_upload_row(tenant, file_hash, status="processing", original_filename="stuck.txt")
    resp = client.post(
        _url(tenant),
        files={"file": ("stuck.txt", content, "text/plain")},
    )
    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "processing"
    # A stuck-'processing' row has no failure_reason to surface — this
    # branch is not the "failed" branch, so it must stay None.
    assert body["previous_failure_reason"] is None
    mock_background.assert_called_once()


def test_unsupported_file_type_rejected_with_400(client, tenant, mock_background):
    resp = client.post(
        _url(tenant),
        files={"file": ("malware.exe", b"binary content", "application/octet-stream")},
    )
    assert resp.status_code == 400
    mock_background.assert_not_called()


def test_empty_file_rejected_with_400(client, tenant, mock_background):
    resp = client.post(
        _url(tenant),
        files={"file": ("empty.txt", b"", "text/plain")},
    )
    assert resp.status_code == 400
    mock_background.assert_not_called()


def test_oversized_file_rejected_with_400(client, tenant, mock_background, monkeypatch):
    # Monkeypatch the cap down rather than actually allocating/uploading
    # a real 20MB+ payload in a test.
    monkeypatch.setattr("app.api.documents.MAX_UPLOAD_BYTES", 10)
    resp = client.post(
        _url(tenant),
        files={"file": ("too_big.txt", b"x" * 11, "text/plain")},
    )
    assert resp.status_code == 400
    mock_background.assert_not_called()


def test_docx_extension_recognized_by_extension_not_just_content_type(client, tenant, mock_background):
    # A minimal but real DOCX byte sequence, built the same way
    # tests/chunking/test_uploaded_document.py does, sent with a generic
    # Content-Type — extension-based detection should still work.
    from io import BytesIO

    from docx import Document as DocxDocument

    document = DocxDocument()
    document.add_paragraph("Real DOCX content for the extension-detection test.")
    buf = BytesIO()
    document.save(buf)
    content = buf.getvalue()
    file_hash = hashlib.sha256(content).hexdigest()
    resp = client.post(
        _url(tenant),
        files={"file": ("real.docx", content, "application/octet-stream")},
    )
    assert resp.status_code == 202
    mock_background.assert_called_once()
    called_kind = mock_background.call_args[0][6]
    assert called_kind == "docx"


# --- Background-task identity under RLS (Phase C layer C3, review HIGH-2) ---


def _real_background_upload(client, tenant, mock_openai_client, monkeypatch, content: bytes):
    """Runs the REAL _process_upload_background (TestClient runs background
    tasks before returning) on an UNIDENTIFIED app_runtime connection — the
    exact situation the deployed API is in — so only the task's own
    set_acting_user call can make its writes pass RLS."""
    from types import SimpleNamespace

    from app.embeddings.client import EMBEDDING_DIMENSIONS
    from tests.conftest import _runtime_connect

    monkeypatch.setattr("app.api.documents.get_connection", lambda: _runtime_connect(tenant._runtime_password))
    mock_openai_client.embeddings.create.return_value = SimpleNamespace(
        data=[SimpleNamespace(embedding=[0.1] * EMBEDDING_DIMENSIONS)]
    )
    resp = client.post(_url(tenant), files={"file": ("bg.txt", content, "text/plain")})
    assert resp.status_code == 202
    file_hash = hashlib.sha256(content).hexdigest()
    with tenant.conn.cursor() as cur:
        cur.execute(
            "SELECT document_id, status, chunk_count, failure_reason FROM documents "
            "WHERE org_id = %s AND file_hash = %s",
            (tenant.org_id, file_hash),
        )
        document_id, status, chunk_count, failure_reason = cur.fetchone()
        cur.execute(
            "SELECT count(*), count(*) FILTER (WHERE org_id::text = %s AND document_id = %s) "
            "FROM chunks WHERE document_id = %s",
            (tenant.org_id, document_id, document_id),
        )
        total, scoped = cur.fetchone()
    tenant.conn.commit()
    return status, chunk_count, failure_reason, total, scoped


def test_background_upload_commits_chunks_under_rls(client, tenant, mock_openai_client, monkeypatch):
    content = b"Background identity test. A real paragraph of text to chunk and embed."
    status, chunk_count, failure_reason, total, scoped = _real_background_upload(
        client, tenant, mock_openai_client, monkeypatch, content
    )
    assert (status, failure_reason) == ("completed", None)
    assert chunk_count >= 1
    assert total == scoped == chunk_count  # every chunk carries this org and this document


def test_background_upload_without_identity_is_rejected_by_rls(client, tenant, mock_openai_client, monkeypatch):
    # Proves the test above is meaningful: with set_acting_user removed,
    # RLS refuses the task's writes and the upload cannot complete.
    monkeypatch.setattr("app.api.documents.set_acting_user", lambda conn, principal: None)
    content = b"Background identity negative control. Text that would otherwise embed fine."
    status, _, _, total, _ = _real_background_upload(client, tenant, mock_openai_client, monkeypatch, content)
    assert status != "completed"
    assert total == 0
