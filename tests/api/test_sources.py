"""Tests for GET /orgs/{org_id}/sources/{doc_id} (app/api/sources.py) —
doc_id IS chunk_id. Runs as the `tenant` fixture's real org_admin
(tests/conftest.py, wired in by tests/api/conftest.py); chunks inserted here
are removed by that fixture's teardown.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

from app.db.schema import CHUNK_COLUMNS
from app.embeddings.pipeline import compute_content_hash


def _insert_chunk(tenant, chunk_id: str) -> dict:
    chunk_text = "Some real chunk text for the sources endpoint test."
    values = {
        "chunk_id": chunk_id,
        "doc_type": "uploaded_document",
        "org_id": tenant.org_id,
        "document_id": tenant.document_id,
        "chunk_text": chunk_text,
        "content_hash": compute_content_hash(chunk_text),
        "section_label": "Section B",
        "source_url": "upload://sourcehash",
        "published_date": date(2026, 2, 2),
        "retrieval_timestamp": datetime.now(timezone.utc),
        "start_seconds": None,
        "end_seconds": None,
        "embedding": None,
        "embedding_model": None,
        "embedded_at": None,
    }
    cols = ", ".join(CHUNK_COLUMNS)
    placeholders = ", ".join(["%s"] * len(CHUNK_COLUMNS))
    with tenant.conn.cursor() as cur:
        cur.execute(f"INSERT INTO chunks ({cols}) VALUES ({placeholders})", tuple(values[c] for c in CHUNK_COLUMNS))
    tenant.conn.commit()
    return values


def _view_audits(tenant) -> list:
    with tenant._admin.cursor() as cur:
        cur.execute(
            "SELECT actor_user_id, object_id, detail FROM audit_log WHERE action = 'doc.view' AND org_id = %s",
            (tenant.org_id,),
        )
        rows = cur.fetchall()
    tenant._admin.commit()
    return rows


def test_source_404_when_chunk_id_not_found(client, tenant):
    missing_id = f"does-not-exist-{uuid.uuid4()}"
    resp = client.get(f"/orgs/{tenant.org_id}/sources/{missing_id}")
    assert resp.status_code == 404
    body = resp.json()
    assert "detail" in body
    assert missing_id in body["detail"]  # echoing the client's own input back is fine
    assert _view_audits(tenant) == []  # success only — a miss writes no doc.view


def test_source_found_returns_full_record_minus_embedding(client, tenant):
    chunk_id = "sourcetest" + uuid.uuid4().hex[:22]
    values = _insert_chunk(tenant, chunk_id)

    resp = client.get(f"/orgs/{tenant.org_id}/sources/{chunk_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["chunk_id"] == chunk_id
    assert body["doc_type"] == "uploaded_document"
    assert body["chunk_text"] == values["chunk_text"]
    assert body["section_label"] == "Section B"
    assert body["source_url"] == "upload://sourcehash"
    assert body["published_date"] == "2026-02-02"
    assert "embedding" not in body  # never ship the 1536-float vector

    [(actor, object_id, detail)] = _view_audits(tenant)
    assert actor == tenant.principal.user_id
    assert object_id == chunk_id
    assert detail["document_id"] == tenant.document_id
    assert detail["org_id"] == tenant.org_id


def test_another_orgs_chunk_is_404_not_403(client, tenant, other_tenant):
    # Asking through your own org for a chunk_id that belongs to a different
    # org looks exactly like asking for one that doesn't exist (design §3.3).
    chunk_id = "othertest" + uuid.uuid4().hex[:23]
    _insert_chunk(other_tenant, chunk_id)
    resp = client.get(f"/orgs/{tenant.org_id}/sources/{chunk_id}")
    assert resp.status_code == 404
    assert _view_audits(tenant) == []


def test_dual_org_admin_cannot_read_org_b_chunk_through_org_a(client, tenant, other_tenant):
    # The caller is org_admin of BOTH orgs, so RLS alone would show org B's
    # row -- only the route's own `AND org_id = %s` keeps the request locked
    # to the org in the path (answer #2). The test above can't tell this
    # apart from RLS; this one can.
    other_tenant.grant(tenant.principal, "org_admin")
    chunk_id = "dualtest" + uuid.uuid4().hex[:24]
    _insert_chunk(other_tenant, chunk_id)

    assert client.get(f"/orgs/{tenant.org_id}/sources/{chunk_id}").status_code == 404
    assert client.get(f"/orgs/{other_tenant.org_id}/sources/{chunk_id}").status_code == 200
