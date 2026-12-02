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
from types import SimpleNamespace
from unittest.mock import MagicMock

import psycopg
import pytest

from app.api.documents import FAILURE_INTERNAL, FAILURE_NO_TEXT, FAILURE_PARTIAL, FAILURE_UNREADABLE
from app.chunking.uploaded_document import EmptyDocumentError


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


def _real_background_upload(client, tenant, mock_openai_client, monkeypatch, content: bytes, filename="bg.txt"):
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
    resp = client.post(_url(tenant), files={"file": (filename, content, "text/plain")})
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


def test_background_upload_failure_is_recorded_under_rls(client, tenant, mock_openai_client, monkeypatch):
    # The mark-failed UPDATE runs as the identified uploader on app_runtime,
    # under 0010's column grants: a failed upload must end 'failed' with a
    # reason, not stuck in 'processing'.
    def boom(*args, **kwargs):
        raise RuntimeError("embedding service down")

    monkeypatch.setattr("app.api.documents.embed_and_insert_chunks", boom)
    content = b"Background failure test. Text whose embedding step will fail."
    status, _, failure_reason, total, _ = _real_background_upload(
        client, tenant, mock_openai_client, monkeypatch, content
    )
    assert status == "failed"
    assert failure_reason == FAILURE_INTERNAL
    assert "embedding service down" not in failure_reason
    assert total == 0


def _raise(exc):
    def f(*args, **kwargs):
        raise exc
    return f


@pytest.mark.parametrize(
    "target, replacement, expected",
    [
        ("chunk_uploaded_document", _raise(EmptyDocumentError("secret-a")), FAILURE_NO_TEXT),
        ("chunk_uploaded_document", _raise(ValueError("bad xref secret-b")), FAILURE_UNREADABLE),
        (
            "embed_and_insert_chunks",
            _raise(psycopg.errors.UniqueViolation(
                'duplicate key value violates unique constraint "x_pkey"\nDETAIL:  Key (k)=(secret-c) already exists.'
            )),
            FAILURE_INTERNAL,
        ),
        (
            "embed_and_insert_chunks",
            lambda *a, **k: SimpleNamespace(failed=1, total=2, failed_chunk_ids=("secret-d",)),
            FAILURE_PARTIAL,
        ),
    ],
    ids=["no-text", "unreadable", "db-error-detail", "partial"],
)
def test_failure_reason_is_a_fixed_sentence_never_exception_text(
    client, tenant, mock_openai_client, monkeypatch, target, replacement, expected
):
    # F1 (DECISIONS #193): failure_reason goes back to the client, so it
    # must never carry exception text, e.g. a DETAIL line's key values.
    monkeypatch.setattr(f"app.api.documents.{target}", replacement)
    content = f"Failure-reason test {target} {expected}".encode()
    status, _, failure_reason, _, _ = _real_background_upload(
        client, tenant, mock_openai_client, monkeypatch, content
    )
    assert status == "failed"
    assert failure_reason == expected
    assert "secret" not in failure_reason


# --- Per-org upload lock (Phase C layer C5) ----------------------------------


def _hold_upload_lock(tenant, org_id: str, file_hash: str):
    """Opens a transaction holding the exact lock upload_document() takes
    for (org_id, file_hash), as a concurrent in-flight upload would."""
    from app.api.documents import _UPLOAD_LOCK_SQL

    holder = tenant.runtime_connection()
    with holder.cursor() as cur:
        cur.execute(_UPLOAD_LOCK_SQL, (org_id, file_hash))
    return holder


def _post_in_thread(client, url: str, content: bytes):
    import threading

    result = {}

    def run():
        try:
            result["resp"] = client.post(url, files={"file": ("same.txt", content, "text/plain")})
        except BaseException as exc:  # surfaced by _response(), not swallowed
            result["exc"] = exc

    t = threading.Thread(target=run)
    t.start()
    return t, result


def _response(result):
    if "exc" in result:
        raise result["exc"]
    return result["resp"]


def _someone_waits_on_an_advisory_lock(tenant) -> bool:
    """True while any backend in this database is blocked on an advisory
    lock: the request thread is the only other session in play, so this
    observes "the upload is waiting on a lock" directly, not by timing."""
    with tenant._admin.cursor() as cur:
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
            "WHERE l.locktype = 'advisory' AND NOT l.granted AND d.datname = current_database())"
        )
        waiting = cur.fetchone()[0]
    tenant._admin.rollback()
    return waiting


def _watch(tenant, t, *, until_waiting: bool, deadline_s: float = 10.0) -> bool:
    """Polls until the request thread finishes, or (if until_waiting) until
    it is seen waiting on an advisory lock, or the deadline. Returns
    whether a wait was ever observed."""
    import time

    end = time.monotonic() + deadline_s
    while time.monotonic() < end and t.is_alive():
        if _someone_waits_on_an_advisory_lock(tenant):
            return True
        if until_waiting:
            time.sleep(0.02)
        else:
            t.join(timeout=0.02)
    return False


def test_another_orgs_identical_upload_does_not_wait_on_this_orgs_lock(client, tenant, other_tenant, mock_background):
    # No cross-org timing tell: org A's in-flight upload of these bytes must
    # not slow org B's upload of the same bytes. The caller administers
    # both orgs so one signed-in identity can reach B's route.
    other_tenant.grant(tenant.principal, "org_admin")
    content = b"Identical bytes two orgs both happen to upload."
    file_hash = hashlib.sha256(content).hexdigest()
    holder = _hold_upload_lock(tenant, tenant.org_id, file_hash)
    try:
        t, result = _post_in_thread(client, f"/orgs/{other_tenant.org_id}/documents/upload", content)
        waited = _watch(tenant, t, until_waiting=False)
        finished_while_a_held_its_lock = not t.is_alive()
    finally:
        holder.rollback()
        holder.close()
        t.join(timeout=10)
    assert not waited, "org B's upload waited on an advisory lock while org A held its own"
    assert finished_while_a_held_its_lock
    assert not t.is_alive()
    assert _response(result).status_code == 202


def test_same_org_identical_upload_still_waits_for_the_first(client, tenant, mock_background):
    # The lock's original job (DECISIONS #114) is unchanged within one org:
    # a second identical upload waits, then reads what the first left.
    content = b"Identical bytes uploaded twice by the same org."
    file_hash = hashlib.sha256(content).hexdigest()
    holder = _hold_upload_lock(tenant, tenant.org_id, file_hash)
    try:
        t, result = _post_in_thread(client, _url(tenant), content)
        waited = _watch(tenant, t, until_waiting=True)
    finally:
        holder.rollback()
        holder.close()
        t.join(timeout=10)
    assert waited, "a same-org identical upload never waited on the in-flight one's lock"
    assert not t.is_alive()
    assert _response(result).status_code == 202



# --- An upload waiting on its lock doesn't stall the worker (review L3) ------


def test_an_upload_waiting_on_its_lock_does_not_stall_other_requests(client, tenant, mock_background):
    # Whole-branch review L3, DECISIONS #191: the upload route makes
    # blocking psycopg calls, including a wait on its advisory lock. As an
    # `async def` route those ran on the event loop, so a same-org duplicate
    # upload waiting on the lock froze every other request on the worker,
    # other orgs' included. As a plain `def` it runs in the threadpool and
    # the loop stays free.
    import threading

    content = b"Duplicate upload that will wait on the lock."
    file_hash = hashlib.sha256(content).hexdigest()
    holder = _hold_upload_lock(tenant, tenant.org_id, file_hash)
    health = {}
    t = h = None
    try:
        t, result = _post_in_thread(client, _url(tenant), content)
        assert _watch(tenant, t, until_waiting=True), "the duplicate upload never waited on the lock"

        h = threading.Thread(target=lambda: health.setdefault("resp", client.get("/health")))
        h.start()
        # Generous: the bug is "/health never answers until the lock is
        # released", so a long wait costs no sensitivity, only CI flakiness.
        h.join(timeout=15)
        answered_while_upload_waited = not h.is_alive() and t.is_alive()
    finally:
        holder.rollback()
        holder.close()
        for thread in (t, h):
            if thread is not None:
                thread.join(timeout=10)
    assert answered_while_upload_waited, "/health stalled behind an upload waiting on its lock"
    assert health["resp"].status_code == 200
    assert _response(result).status_code == 202


def test_empty_file_failure_keeps_the_file_name_out_of_the_log(client, tenant, mock_openai_client, monkeypatch, caplog):
    # MED-1 (DECISIONS #193): the real chunker's EmptyDocumentError is logged
    # in full, so its message must name the file_hash, not the file name.
    with caplog.at_level("INFO"):
        status, _, failure_reason, _, _ = _real_background_upload(
            client, tenant, mock_openai_client, monkeypatch, b"   \n\t  \n", filename="NAME-SECRET.txt"
        )
    assert (status, failure_reason) == ("failed", FAILURE_NO_TEXT)
    assert "NAME-SECRET" not in caplog.text
    assert tenant.org_id in caplog.text


def test_database_error_detail_stays_out_of_the_upload_log(client, tenant, mock_openai_client, monkeypatch, caplog):
    # LOW-3: a real database error's DETAIL line never reaches the log.
    def boom(conn, *args, **kwargs):
        with conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE upload_log_t (k text PRIMARY KEY)")
            cur.execute("INSERT INTO upload_log_t VALUES ('ROW-SECRET'), ('ROW-SECRET')")

    monkeypatch.setattr("app.api.documents.embed_and_insert_chunks", boom)
    with caplog.at_level("INFO"):
        status, _, failure_reason, _, _ = _real_background_upload(
            client, tenant, mock_openai_client, monkeypatch, b"Detail-in-log test text."
        )
    assert (status, failure_reason) == ("failed", FAILURE_INTERNAL)
    assert "UniqueViolation" in caplog.text
    assert "ROW-SECRET" not in caplog.text
