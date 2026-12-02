"""Org-scoped retrieval (Phase C layer C4, DECISIONS #181, design §3.2/§15):
the candidate pool comes from exactly one org, filtered before ranking, and
keeps full recall even when the planner would otherwise reach for the HNSW
index.

Corpus vectors here are synthetic (seeded Gaussian clusters standing in for
shared grant topics across orgs), not real embeddings — real ones would need
OpenAI calls. What they reproduce is the shape that matters: a small org whose
content sits on the same topics as much larger orgs.
"""

from __future__ import annotations

import random
from datetime import datetime, timezone
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from pgvector.psycopg import register_vector

from app.db.schema import CHUNK_COLUMNS
from app.rag.retrieval import _CANDIDATES_SQL, CANDIDATE_POOL_SIZE, fetch_candidates, retrieve
from tests.conftest import make_tenant

_DIM = 1536
_INSERT_SQL = f"INSERT INTO chunks ({', '.join(CHUNK_COLUMNS)}) VALUES ({', '.join(['%s'] * len(CHUNK_COLUMNS))})"


def _unit(v):
    n = sum(x * x for x in v) ** 0.5
    return [x / n for x in v]


def _near(rng, center, sigma=0.025):
    return _unit([c + rng.gauss(0, sigma) for c in center])


def _cos(a, b):
    return sum(x * y for x, y in zip(a, b))


def _insert(admin, tenant, vectors, prefix) -> list[str]:
    now = datetime.now(timezone.utc)
    ids, rows = [], []
    for i, v in enumerate(vectors):
        chunk_id = f"{prefix}-{i}"
        values = {
            "chunk_id": chunk_id,
            "doc_type": "org_scoped_retrieval_test",
            "org_id": tenant.org_id,
            "document_id": tenant.document_id,
            "chunk_text": f"synthetic chunk {chunk_id}",
            "content_hash": "synthetic",
            "section_label": None,
            "source_url": "upload://org-scoped-retrieval-test",
            "published_date": None,
            "retrieval_timestamp": now,
            "start_seconds": None,
            "end_seconds": None,
            "embedding": v,
            "embedding_model": "synthetic",
            "embedded_at": now,
        }
        ids.append(chunk_id)
        rows.append(tuple(values[c] for c in CHUNK_COLUMNS))
    register_vector(admin)
    with admin.cursor() as cur:
        cur.executemany(_INSERT_SQL, rows)
    admin.commit()
    return ids


def _pool_ids(conn, query_vector, org_id, size=CANDIDATE_POOL_SIZE) -> list[str]:
    rows = fetch_candidates(conn, query_vector, org_id, size)
    conn.commit()
    return [r[0] for r in rows]


# --- isolation ---------------------------------------------------------------


def test_dual_org_admin_pool_holds_only_the_requested_org(tenant, other_tenant):
    # The caller administers BOTH orgs, so RLS alone would let org B's rows
    # into org A's pool. Identical vectors in both orgs: only the explicit
    # org filter separates them.
    other_tenant.grant(tenant.principal, "org_admin")
    rng = random.Random(4)
    vectors = [_unit([rng.gauss(0, 1) for _ in range(_DIM)]) for _ in range(5)]
    a_ids = _insert(tenant._admin, tenant, vectors, f"dual-a-{tenant.org_id[:8]}")
    b_ids = _insert(tenant._admin, other_tenant, vectors, f"dual-b-{other_tenant.org_id[:8]}")

    assert set(_pool_ids(tenant.conn, vectors[0], tenant.org_id)) == set(a_ids)
    # Same connection, same person, other org in the request: B's rows ARE
    # visible to them (RLS allows it), so the filter above is what did the work.
    assert set(_pool_ids(tenant.conn, vectors[0], other_tenant.org_id)) == set(b_ids)


@pytest.mark.parametrize("bad", [None, [], ("a", "b"), 42])
def test_org_id_must_be_exactly_one(tenant, bad):
    client = MagicMock()
    with pytest.raises(TypeError):
        retrieve(tenant.conn, client, "anything", org_id=bad)
    # Refused before the embedding call — a bad org_id never costs an API request.
    client.embeddings.create.assert_not_called()


def test_org_id_string_must_be_a_uuid(tenant):
    with pytest.raises(ValueError):
        retrieve(tenant.conn, MagicMock(), "anything", org_id="not-a-uuid")


# --- recall (the C4 blocking sub-task) ---------------------------------------


@pytest.fixture(scope="module")
def corpus():
    """Org A: 60 chunks on 5 topics. Three noise orgs: 300 chunks each across
    20 topics, including A's 5 — so the nearest neighbors of an A-topic query
    are mostly other orgs' rows, the case where post-filtering an HNSW scan
    starves A's pool. Module-scoped: building it is the slow part."""
    rng = random.Random(181)
    topics = [_unit([rng.gauss(0, 1) for _ in range(_DIM)]) for _ in range(20)]
    with make_tenant("recalla") as a, make_tenant("recalln0") as n0, make_tenant("recalln1") as n1, make_tenant(
        "recalln2"
    ) as n2:
        a_vectors = [_near(rng, topics[i % 5]) for i in range(60)]
        a_ids = _insert(a._admin, a, a_vectors, f"recall-a-{a.org_id[:8]}")
        for k, n in enumerate((n0, n1, n2)):
            _insert(a._admin, n, [_near(rng, topics[i % 20]) for i in range(300)], f"recall-n{k}-{n.org_id[:8]}")
        with a._admin.cursor() as cur:
            cur.execute("ANALYZE chunks")
        a._admin.commit()
        queries = [_near(rng, topics[q % 5]) for q in range(10)]
        truth = []
        for q in queries:
            ranked = sorted(zip(a_ids, a_vectors), key=lambda iv: -_cos(q, iv[1]))
            truth.append([cid for cid, _ in ranked[:CANDIDATE_POOL_SIZE]])
        yield a, queries, truth


def _force_index_preference(conn):
    # Worst case on purpose: no seq scan, no bitmap scan, and sorting priced
    # as prohibitive, so an index that returns rows already in distance
    # order (HNSW) is the planner's favorite, at its default candidate list.
    # This is what a much larger `chunks` table can make the planner choose
    # on its own, chunks_org_id_idx notwithstanding.
    with conn.cursor() as cur:
        cur.execute("SET enable_seqscan = off")
        cur.execute("SET enable_bitmapscan = off")
        cur.execute("SET enable_sort = off")
        cur.execute("SET hnsw.ef_search = 40")
    conn.commit()


def test_recall_is_exact_even_when_the_planner_prefers_an_index(corpus):
    # The fenced query can't use HNSW under any setting, so this is exact by
    # construction; what makes it a real check is pairing it with the
    # negative control and the plan test below. Compared as sets: Python
    # ranks float64 truth while pgvector stores float32, so a near-tie could
    # legitimately swap two neighbors' order.
    a, queries, truth = corpus
    conn = a.runtime_connection()
    try:
        _force_index_preference(conn)
        for q, expected in zip(queries, truth):
            got = _pool_ids(conn, q, a.org_id)
            assert len(got) == CANDIDATE_POOL_SIZE
            assert set(got) == set(expected)
    finally:
        conn.close()


def test_negative_control_unfenced_hnsw_query_loses_recall_on_this_corpus(corpus):
    # Proves the corpus and settings above really reproduce §3.2's failure:
    # the same filter without the CTE fence goes through the HNSW index and
    # returns a starved pool. If this ever stops failing to recall, the
    # recall test above has stopped testing anything.
    a, queries, truth = corpus
    conn = a.runtime_connection()
    unfenced = (
        "SELECT chunk_id FROM chunks WHERE org_id = %s AND embedding IS NOT NULL "
        "ORDER BY embedding <=> %s::vector LIMIT %s"
    )
    try:
        _force_index_preference(conn)
        hits = 0
        with conn.cursor() as cur:
            for q, expected in zip(queries, truth):
                cur.execute(unfenced, (UUID(a.org_id), q, CANDIDATE_POOL_SIZE))
                hits += len({r[0] for r in cur.fetchall()} & set(expected))
        conn.rollback()
        assert hits / (CANDIDATE_POOL_SIZE * len(queries)) < 0.5
    finally:
        conn.close()


@pytest.mark.parametrize("settings", ["default", "no_seqscan", "hostile"])
def test_candidate_query_never_uses_the_hnsw_index(corpus, settings):
    a, queries, _ = corpus
    conn = a.runtime_connection()
    try:
        if settings == "hostile":
            _force_index_preference(conn)
        with conn.cursor() as cur:
            if settings == "no_seqscan":
                cur.execute("SET enable_seqscan = off")
            cur.execute("EXPLAIN " + _CANDIDATES_SQL, (queries[0], UUID(a.org_id), CANDIDATE_POOL_SIZE))
            plan = "\n".join(r[0] for r in cur.fetchall())
        conn.rollback()
        assert "chunks_embedding_hnsw_idx" not in plan, plan
        if settings != "default":
            # Either org_id-led index will do: 0009's, or the (org_id,
            # chunk_id) primary key since 0011 (#192).
            assert "chunks_org_id_idx" in plan or "chunks_pkey" in plan, plan
    finally:
        conn.close()
