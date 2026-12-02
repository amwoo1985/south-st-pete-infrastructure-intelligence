"""Tests for app/embeddings/pipeline.py against the real local Postgres
(see tests/db/conftest.py for the transactional-rollback strategy). The
OpenAI side is still faked (a MagicMock client, same approach as
tests/embeddings/test_client.py) — this suite's job is to verify the
DB/idempotency/partial-failure behavior, not to re-verify the embeddings
client itself.

Org-scoped (Phase C layer C1/C3, DECISIONS #181): `chunks.org_id`/
`document_id` are required (migration 0007) and, under migration 0008's
RLS, every write needs a real `org_admin` identity, not an unidentified
`app_runtime` connection. This suite's own point is pipeline/idempotency
logic, not tenancy — so `tenant` (tests/conftest.py) bootstraps ONE real org + one
real org_admin + one real `documents` row once per test (via the
privileged role, same pattern as tests/db/test_tenancy.py/
test_vault_rls.py) and yields a connection already identified as that
org_admin, plus the org_id/document_id every embed_and_insert_chunk(s)
call now requires explicitly.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.chunking.base import Chunk, make_chunk_id
from app.db.connection import get_connection
from app.provenance import Attribution
from app.embeddings.client import EMBEDDING_DIMENSIONS
from app.embeddings.pipeline import (
    _insert_chunk_row,
    chunk_already_embedded,
    compute_content_hash,
    embed_and_insert_chunk,
    embed_and_insert_chunks,
)


def _valid_embedding(fill: float = 0.1) -> list[float]:
    return [fill] * EMBEDDING_DIMENSIONS


def _fake_client(**embeddings_create_kwargs) -> MagicMock:
    client = MagicMock()
    client.embeddings.create = MagicMock(**embeddings_create_kwargs)
    return client


def _fake_response(embedding: list) -> SimpleNamespace:
    return SimpleNamespace(data=[SimpleNamespace(embedding=embedding)])


def _make_chunk(identity_suffix: str, text: str = "some real chunk text") -> Chunk:
    source_url = f"https://www.stpete.org/test/{identity_suffix}"
    return Chunk(
        chunk_id=make_chunk_id(source_url, identity_suffix),
        doc_type="test_doc_type",
        text=text,
        section_label=f"Section {identity_suffix}",
        attribution=Attribution(
            source_url=source_url,
            retrieval_timestamp=datetime(2026, 8, 21, tzinfo=timezone.utc),
            published_date=date(2026, 8, 13),
        ),
    )


# --- Pre-check / idempotency ------------------------------------------------


def test_chunk_already_embedded_false_for_unseen_chunk_id(tenant):
    assert chunk_already_embedded(tenant.conn, tenant.org_id, "does-not-exist") is False


def test_embed_and_insert_chunk_skips_and_makes_no_api_call_when_chunk_id_exists(tenant):
    chunk = _make_chunk("skip-test")
    client = _fake_client(return_value=_fake_response(_valid_embedding()))

    first = embed_and_insert_chunk(
        tenant.conn, client, chunk, org_id=tenant.org_id, document_id=tenant.document_id, commit=False
    )
    assert first == "inserted"
    assert client.embeddings.create.call_count == 1

    second = embed_and_insert_chunk(
        tenant.conn, client, chunk, org_id=tenant.org_id, document_id=tenant.document_id, commit=False
    )
    assert second == "skipped"
    # No second API call — the whole point of the pre-check per
    # .claude/rules/deploy.md's idempotency-key-before-external-write rule.
    assert client.embeddings.create.call_count == 1


# --- Content-staleness (DECISIONS #154): same chunk_id, changed text ------


def test_embed_and_insert_chunk_reembeds_and_updates_in_place_when_text_changes(tenant):
    """The real scenario DECISIONS #154 exists to fix: a source recrawl
    produces the SAME chunk_id (identity unchanged — chunk_id is never
    derived from body text, app/chunking/base.py) but genuinely DIFFERENT
    chunk_text (e.g. a corrected dollar figure). The old chunk_id-only
    pre-check would have silently skipped this forever; the content_hash
    pre-check must detect the change, pay for exactly one real re-embed,
    and UPDATE the existing row in place — not skip, and not duplicate."""
    chunk_id = make_chunk_id("https://www.stpete.org/test/staleness", "same-identity")
    original = Chunk(
        chunk_id=chunk_id,
        doc_type="test_doc_type",
        text="the grant is worth $10,000",
        section_label="Section staleness",
        attribution=Attribution(
            source_url="https://www.stpete.org/test/staleness",
            retrieval_timestamp=datetime(2026, 8, 21, tzinfo=timezone.utc),
            published_date=date(2026, 8, 13),
        ),
    )
    revised = Chunk(
        chunk_id=chunk_id,  # same identity — simulates a real recrawl, not a new chunk
        doc_type="test_doc_type",
        text="the grant is worth $12,500",  # genuinely different content
        section_label="Section staleness",
        attribution=original.attribution,
    )

    client = _fake_client(
        side_effect=[
            _fake_response(_valid_embedding(0.1)),
            _fake_response(_valid_embedding(0.9)),
        ]
    )

    first = embed_and_insert_chunk(
        tenant.conn, client, original, org_id=tenant.org_id, document_id=tenant.document_id, commit=False
    )
    assert first == "inserted"
    assert client.embeddings.create.call_count == 1

    second = embed_and_insert_chunk(
        tenant.conn, client, revised, org_id=tenant.org_id, document_id=tenant.document_id, commit=False
    )
    assert second == "updated"
    # A real second embed call was paid for — the content genuinely
    # changed, this is NOT the free skip path.
    assert client.embeddings.create.call_count == 2

    with tenant.conn.cursor() as cur:
        cur.execute(
            "SELECT chunk_text, content_hash FROM chunks WHERE chunk_id = %s", (chunk_id,)
        )
        chunk_text, content_hash = cur.fetchone()
    # Same row (same chunk_id), new text — never a duplicate.
    assert chunk_text == "the grant is worth $12,500"
    assert content_hash == compute_content_hash("the grant is worth $12,500")

    with tenant.conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM chunks WHERE chunk_id = %s", (chunk_id,))
        (row_count,) = cur.fetchone()
    assert row_count == 1


def test_embed_and_insert_chunk_skips_when_content_genuinely_unchanged(tenant):
    """The other real branch DECISIONS #154 must not break: a chunk_id
    that already exists AND whose text is byte-identical to what's
    already stored must still skip with zero API calls — this is the
    property that keeps a weekly recrawl over mostly-unchanged live pages
    cheap (DECISIONS #126/#134)."""
    chunk = _make_chunk("unchanged-test", text="this text never changes")
    client = _fake_client(return_value=_fake_response(_valid_embedding()))

    first = embed_and_insert_chunk(
        tenant.conn, client, chunk, org_id=tenant.org_id, document_id=tenant.document_id, commit=False
    )
    assert first == "inserted"

    # A fresh Chunk object, same identity AND same text (exactly what a
    # recrawl of an unchanged live page produces) — not literally the same
    # Python object, to prove this is a real content comparison, not an
    # object-identity shortcut.
    same_content_again = _make_chunk("unchanged-test", text="this text never changes")
    second = embed_and_insert_chunk(
        tenant.conn,
        client,
        same_content_again,
        org_id=tenant.org_id,
        document_id=tenant.document_id,
        commit=False,
    )
    assert second == "skipped"
    assert client.embeddings.create.call_count == 1


def test_embed_and_insert_chunk_reembeds_a_row_with_null_content_hash_even_if_text_matches(
    tenant, monkeypatch
):
    """Real, disclosed transition-state behavior (DECISIONS #154): a row
    written before scripts/backfill_content_hash.py has reached it carries
    content_hash IS NULL. _existing_content_hash() treats that the same as
    "differs" — deliberately conservative, so any such row gets a real
    content_hash filled in the next time it's processed instead of being
    silently skipped forever.

    This transient state can only exist BEFORE the migration locks
    content_hash NOT NULL (app/db/schema.py) — once locked (as this
    suite's own shared dev DB now is, after a real local run of
    scripts/backfill_content_hash.py), the live NOT NULL constraint
    correctly makes a literal NULL content_hash row impossible to insert
    at all, so this test cannot (and should not) recreate that state via a
    raw INSERT against a live, already-migrated table. Instead it
    monkeypatches `_existing_content_hash` — the one function whose return
    value this scenario is actually about — to report exactly the shape a
    real not-yet-backfilled row would have (row_exists=True,
    stored_hash=None), and confirms `embed_and_insert_chunk` reacts
    correctly: pays for a real embed call and labels the outcome
    "updated", not "skipped"."""
    chunk = _make_chunk("null-hash-migration-test", text="pre-existing text")

    monkeypatch.setattr(
        "app.embeddings.pipeline._existing_content_hash",
        lambda conn, org_id, chunk_id: (True, None),
    )

    client = _fake_client(return_value=_fake_response(_valid_embedding()))
    outcome = embed_and_insert_chunk(
        tenant.conn, client, chunk, org_id=tenant.org_id, document_id=tenant.document_id, commit=False
    )

    assert outcome == "updated"
    assert client.embeddings.create.call_count == 1
    with tenant.conn.cursor() as cur:
        cur.execute("SELECT content_hash FROM chunks WHERE chunk_id = %s", (chunk.chunk_id,))
        (content_hash,) = cur.fetchone()
    assert content_hash == compute_content_hash("pre-existing text")


def test_advisory_lock_serializes_concurrent_sessions_on_the_same_key():
    """api-review pre-commit finding (DECISIONS #114): the skip-check in
    embed_and_insert_chunk (and the equivalent file_hash check in
    app/api/documents.py) used to be plain check-then-act with no lock —
    two callers racing on the same key could both see "not yet done" and
    both pay for a redundant external API call before either committed.
    The fix is `pg_advisory_xact_lock(hashtext(key)::bigint)` acquired
    before the check. This test proves the primitive itself actually
    blocks a second, independent session on the same key until the first
    session's transaction ends — not just that the SQL is valid syntax
    (every other test in this file already proves that by passing).
    No tenancy/RLS involved at all (a bare advisory lock, no table
    touched) — uses a plain get_connection(), not `tenant`."""
    import threading

    key = "advisory-lock-serialization-test-key"
    lock_sql = "SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)"

    conn_a = get_connection()
    conn_b = get_connection()
    try:
        with conn_a.cursor() as cur:
            cur.execute(lock_sql, (key,))  # acquired; conn_a's transaction stays open

        acquired_b = threading.Event()

        def acquire_on_b() -> None:
            with conn_b.cursor() as cur:
                cur.execute(lock_sql, (key,))  # should block until conn_a commits/rolls back
            acquired_b.set()

        t = threading.Thread(target=acquire_on_b)
        t.start()
        # conn_b must NOT have acquired the lock while conn_a still holds it.
        still_blocked = not acquired_b.wait(timeout=0.5)
        assert still_blocked, "second session acquired the lock while the first still held it"

        conn_a.commit()  # releases conn_a's advisory lock
        t.join(timeout=5)
        assert acquired_b.is_set(), "second session never acquired the lock after the first released it"
    finally:
        conn_a.rollback()
        conn_b.rollback()
        conn_a.close()
        conn_b.close()


# --- Insert correctness: every Chunk field lands in the right column -------


def test_embed_and_insert_chunk_persists_all_fields(tenant):
    chunk = _make_chunk("full-fields", text="the real text to embed")
    embedding = _valid_embedding(0.25)
    client = _fake_client(return_value=_fake_response(embedding))

    outcome = embed_and_insert_chunk(
        tenant.conn, client, chunk, org_id=tenant.org_id, document_id=tenant.document_id, commit=False
    )
    assert outcome == "inserted"

    with tenant.conn.cursor() as cur:
        cur.execute(
            "SELECT chunk_id, doc_type, org_id, document_id, chunk_text, content_hash, "
            "section_label, source_url, published_date, retrieval_timestamp, start_seconds, "
            "end_seconds, embedding, embedding_model, embedded_at FROM chunks "
            "WHERE chunk_id = %s",
            (chunk.chunk_id,),
        )
        row = cur.fetchone()

    assert row is not None
    (
        chunk_id,
        doc_type,
        org_id_col,
        document_id_col,
        chunk_text,
        content_hash,
        section_label,
        source_url,
        published_date,
        retrieval_timestamp,
        start_seconds,
        end_seconds,
        embedding_col,
        embedding_model,
        embedded_at,
    ) = row

    assert chunk_id == chunk.chunk_id
    assert doc_type == "test_doc_type"
    assert str(org_id_col) == tenant.org_id
    assert str(document_id_col) == tenant.document_id
    assert chunk_text == "the real text to embed"
    assert content_hash == compute_content_hash("the real text to embed")
    assert section_label == chunk.section_label
    assert source_url == chunk.attribution.source_url
    assert published_date == chunk.attribution.published_date
    assert retrieval_timestamp == chunk.attribution.retrieval_timestamp
    assert start_seconds is None
    assert end_seconds is None
    assert embedding_col.to_list() == pytest.approx(embedding)
    assert embedding_model == "text-embedding-3-small"
    assert embedded_at is not None


# --- Upsert semantics at the SQL layer (defensive: a concurrent re-run) ----


def test_insert_chunk_row_on_conflict_updates_text(tenant):
    chunk = _make_chunk("upsert-test", text="original text")
    _insert_chunk_row(
        tenant.conn,
        chunk,
        _valid_embedding(0.1),
        "text-embedding-3-small",
        datetime.now(timezone.utc),
        compute_content_hash("original text"),
        tenant.org_id,
        tenant.document_id,
    )

    updated_chunk = _make_chunk("upsert-test", text="revised text")
    assert updated_chunk.chunk_id == chunk.chunk_id
    _insert_chunk_row(
        tenant.conn,
        updated_chunk,
        _valid_embedding(0.9),
        "text-embedding-3-small",
        datetime.now(timezone.utc),
        compute_content_hash("revised text"),
        tenant.org_id,
        tenant.document_id,
    )

    with tenant.conn.cursor() as cur:
        cur.execute(
            "SELECT chunk_text, content_hash FROM chunks WHERE chunk_id = %s", (chunk.chunk_id,)
        )
        chunk_text, content_hash = cur.fetchone()
    assert chunk_text == "revised text"
    assert content_hash == compute_content_hash("revised text")
    tenant.conn.rollback()


# --- Partial-failure handling: embed succeeds, DB write fails --------------


def test_db_failure_after_successful_embed_rolls_back_and_reraises_original(tenant, monkeypatch):
    chunk = _make_chunk("db-fail-test")
    client = _fake_client(return_value=_fake_response(_valid_embedding()))

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated DB write failure")

    monkeypatch.setattr("app.embeddings.pipeline._insert_chunk_row", _boom)

    with pytest.raises(RuntimeError, match="simulated DB write failure"):
        embed_and_insert_chunk(
            tenant.conn, client, chunk, org_id=tenant.org_id, document_id=tenant.document_id, commit=False
        )

    # The connection must still be usable after the pipeline's own
    # rollback() — proves this isn't left in Postgres's "current
    # transaction is aborted" state.
    with tenant.conn.cursor() as cur:
        cur.execute("SELECT 1")
        assert cur.fetchone() == (1,)

    assert chunk_already_embedded(tenant.conn, tenant.org_id, chunk.chunk_id) is False


def test_rollback_failure_does_not_mask_the_original_error(tenant, monkeypatch):
    chunk = _make_chunk("rollback-fail-test")
    client = _fake_client(return_value=_fake_response(_valid_embedding()))

    def _boom_insert(*args, **kwargs):
        raise ValueError("original DB error")

    def _boom_rollback():
        raise RuntimeError("rollback itself also failed")

    monkeypatch.setattr("app.embeddings.pipeline._insert_chunk_row", _boom_insert)
    monkeypatch.setattr(tenant.conn, "rollback", _boom_rollback)

    # .claude/rules/data.md: best-effort cleanup, but always surface the
    # ORIGINAL error, not a failure encountered while cleaning up.
    with pytest.raises(ValueError, match="original DB error"):
        embed_and_insert_chunk(
            tenant.conn, client, chunk, org_id=tenant.org_id, document_id=tenant.document_id, commit=False
        )


# --- Batch behavior: one bad chunk doesn't abort the rest -------------------


def test_embed_and_insert_chunks_batch_continues_past_one_failure(tenant):
    good_chunk_1 = _make_chunk("batch-good-1", text="good chunk one text")
    bad_chunk = _make_chunk("batch-bad", text="this chunk's embed call always fails")
    good_chunk_2 = _make_chunk("batch-good-2", text="good chunk two text")

    client = MagicMock()

    def _create(*, input: str, model: str, **_kwargs):
        if input == bad_chunk.text:
            raise ValueError("simulated embed failure")
        return _fake_response(_valid_embedding())

    client.embeddings.create = MagicMock(side_effect=_create)

    try:
        result = embed_and_insert_chunks(
            tenant.conn,
            client,
            [good_chunk_1, bad_chunk, good_chunk_2],
            org_id=tenant.org_id,
            document_id=tenant.document_id,
        )

        assert result.inserted == 2
        assert result.failed == 1
        assert result.skipped == 0
        assert result.failed_chunk_ids == (bad_chunk.chunk_id,)
        assert result.total == 3

        assert chunk_already_embedded(tenant.conn, tenant.org_id, good_chunk_1.chunk_id) is True
        assert chunk_already_embedded(tenant.conn, tenant.org_id, good_chunk_2.chunk_id) is True
        assert chunk_already_embedded(tenant.conn, tenant.org_id, bad_chunk.chunk_id) is False
    finally:
        # Batch calls commit per-chunk (default commit=True) — clean up the
        # two real commits this test made, since the `tenant` fixture's own
        # teardown deletes by org_id anyway, but doing it here too (in
        # `finally`) keeps this test's own intent explicit and guards
        # against an assertion failure above still leaving rows that would
        # skew chunk_already_embedded on a later test in the same run.
        with tenant.conn.cursor() as cur:
            cur.execute(
                "DELETE FROM chunks WHERE chunk_id IN (%s, %s)",
                (good_chunk_1.chunk_id, good_chunk_2.chunk_id),
            )
        tenant.conn.commit()
