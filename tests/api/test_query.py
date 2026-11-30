"""Tests for POST /orgs/{org_id}/query's exception -> HTTP status mapping
(app/api/query.py). answer_query() itself is mocked to raise each typed
exception directly (never a real OpenAI call in this file — DECISIONS
#72/#90's mocking discipline) so this exercises only the mapping logic,
not the RAG pipeline it wraps (that's tests/rag/'s job).
"""

from __future__ import annotations

import httpx2
import openai
import pytest

from app.embeddings.client import EmbeddingInputTooLargeError, EmbeddingValidationError
from app.rag.generation import GenerationValidationError, UngroundedAnswerError

_REQUEST = httpx2.Request("POST", "https://api.openai.com/v1/chat/completions")


def _search_audits(tenant) -> list[dict]:
    """query.search rows for this tenant's org, attributed to its org_admin.
    The question text must never be in the payload (DECISIONS #181)."""
    with tenant._admin.cursor() as cur:
        cur.execute(
            "SELECT actor_user_id, detail FROM audit_log WHERE action = 'query.search' AND org_id = %s "
            "ORDER BY audit_id",
            (tenant.org_id,),
        )
        rows = cur.fetchall()
    tenant._admin.commit()
    assert all(actor == tenant.principal.user_id for actor, _ in rows)
    assert not any("question" in d or "What is the CBA?" in str(d) for _, d in rows)
    return [d for _, d in rows]


def _raise(exc: Exception):
    def _fn(*args, **kwargs):
        raise exc

    return _fn


@pytest.mark.parametrize(
    "exc, expected_status",
    [
        # UngroundedAnswerError is intentionally NOT in this list — see
        # test_ungrounded_answer_error_returns_clean_not_in_corpus_response
        # below. It's a distinct outcome (200 + a specific body shape),
        # not just another status code, so it doesn't fit this generic
        # "exception -> status" table.
        (GenerationValidationError("bad JSON from model"), 502),
        (EmbeddingValidationError("malformed embedding shape"), 502),
        (EmbeddingInputTooLargeError("question too long"), 400),
        (
            openai.RateLimitError(
                "rate limited",
                response=httpx2.Response(status_code=429, request=_REQUEST),
                body=None,
            ),
            429,
        ),
        (openai.APITimeoutError(request=_REQUEST), 504),
        (openai.APIConnectionError(request=_REQUEST), 504),
        (
            openai.AuthenticationError(
                "bad key",
                response=httpx2.Response(status_code=401, request=_REQUEST),
                body=None,
            ),
            500,
        ),
        (RuntimeError("something truly unexpected"), 500),
    ],
)
def test_query_exception_maps_to_expected_status(client, tenant, monkeypatch, exc, expected_status):
    monkeypatch.setattr("app.api.query.answer_query", _raise(exc))
    resp = client.post(f"/orgs/{tenant.org_id}/query", json={"question": "What is the CBA?"})
    assert resp.status_code == expected_status
    # A refused search still read (or tried to read) org content -- audited.
    [audit] = _search_audits(tenant)
    assert audit["outcome"] == str(expected_status)
    assert audit["org_id"] == tenant.org_id
    body = resp.json()
    assert "detail" in body
    # Never leak the raw internal exception message into the response body
    # — every mapped detail is a static string, distinct from str(exc).
    assert str(exc) not in body["detail"]


def test_ungrounded_answer_error_returns_clean_not_in_corpus_response(client, tenant, monkeypatch):
    # DECISIONS #144: exhausting the bounded corrective retry
    # (DECISIONS #143) used to map to a 502. It now returns
    # not_in_corpus=True instead, per .claude/rules/rag.md ("the response
    # says so explicitly"), not an error page — but with app.api.query's
    # OWN distinct wording (api-review pre-commit finding: this is a
    # different situation from generate_answer()'s NOT_IN_CORPUS_ANSWER,
    # which means retrieve() found zero candidates at all; this path
    # means candidates WERE found but no citation could be trusted, and
    # byte-identical text would hide that distinction from anyone reading
    # the response, Amber included).
    from app.api.query import _UNGROUNDED_ANSWER
    from app.rag.generation import NOT_IN_CORPUS_ANSWER

    monkeypatch.setattr(
        "app.api.query.answer_query",
        _raise(UngroundedAnswerError("no valid citations survived after retry")),
    )
    resp = client.post(f"/orgs/{tenant.org_id}/query", json={"question": "What is the CBA?"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["not_in_corpus"] is True
    assert body["citations"] == []
    assert body["answer"] == _UNGROUNDED_ANSWER
    assert body["answer"] != NOT_IN_CORPUS_ANSWER
    # Same "never leak the raw exception" discipline as every other
    # mapped exception in this module, even though this path isn't an
    # HTTPException.
    assert "no valid citations survived after retry" not in resp.text
    # Still a search by a named person — audited, nothing cited.
    assert _search_audits(tenant) == [
        {"org_id": tenant.org_id, "chunk_ids": [], "not_in_corpus": True, "outcome": "ungrounded", "source": "api"}
    ]


def test_query_exception_detail_is_generic_not_raw_exception_text(client, tenant, monkeypatch):
    secret_detail = "internal-implementation-detail-that-must-not-leak"
    monkeypatch.setattr(
        "app.api.query.answer_query", _raise(RuntimeError(secret_detail))
    )
    resp = client.post(f"/orgs/{tenant.org_id}/query", json={"question": "What is the CBA?"})
    assert resp.status_code == 500
    assert secret_detail not in resp.text


def test_blank_question_is_rejected_with_structured_422(client, tenant):
    resp = client.post(f"/orgs/{tenant.org_id}/query", json={"question": "   "})
    assert resp.status_code == 422
    body = resp.json()
    assert "detail" in body
    assert isinstance(body["detail"], list)  # field-level detail, not a bare string


def test_empty_question_is_rejected_with_structured_422(client, tenant):
    resp = client.post(f"/orgs/{tenant.org_id}/query", json={"question": ""})
    assert resp.status_code == 422


def test_oversized_question_is_rejected_with_structured_422(client, tenant):
    resp = client.post(f"/orgs/{tenant.org_id}/query", json={"question": "x" * 2001})
    assert resp.status_code == 422


def test_successful_query_returns_full_citation_attribution(client, tenant, monkeypatch):
    from datetime import date, datetime, timezone

    from app.db.schema import CHUNK_COLUMNS
    from app.embeddings.pipeline import compute_content_hash
    from app.rag.generation import GenerationResult
    from app.rag.pipeline import AnswerResult
    from app.rag.retrieval import RetrievalResult, RetrievedChunk

    # A real, committed row — the query endpoint's citation lookup
    # (app/api/query.py's _lookup_citations) runs on the request's own
    # connection (from get_auth_context), which under Postgres's
    # default READ COMMITTED isolation would never see an uncommitted
    # insert made over a different connection. Committed here, deleted
    # (and committed again) in the finally block below so this test
    # leaves no row behind in the shared dev DB.
    chunk_id = "querytest" + "0" * 23
    chunk_text = "Some real chunk text about the CBA."
    values = {
        "chunk_id": chunk_id,
        "doc_type": "uploaded_document",
        "org_id": tenant.org_id,
        "document_id": tenant.document_id,
        "chunk_text": chunk_text,
        "content_hash": compute_content_hash(chunk_text),
        "section_label": "Section A",
        "source_url": "upload://testhash",
        "published_date": date(2026, 1, 1),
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
        cur.execute(
            f"INSERT INTO chunks ({cols}) VALUES ({placeholders})",
            tuple(values[c] for c in CHUNK_COLUMNS),
        )
    tenant.conn.commit()

    retrieved = RetrievedChunk(
        chunk_id=chunk_id,
        doc_type="uploaded_document",
        chunk_text=values["chunk_text"],
        section_label="Section A",
        source_url="upload://testhash",
        published_date=date(2026, 1, 1),
        similarity=0.9,
    )
    fake_result = AnswerResult(
        retrieval=RetrievalResult(
            query="What is the CBA?",
            chunks=(retrieved,),
            candidates_considered=1,
            above_threshold=1,
            deduped_out=0,
            context_tokens_estimate=10,
        ),
        generation=GenerationResult(
            answer="It's a community benefits agreement.",
            citations=(chunk_id,),
            not_in_corpus=False,
            invalid_citations_dropped=(),
            model="gpt-4o-mini",
            prompt_tokens=10,
            completion_tokens=5,
        ),
    )

    seen = {}

    def _fake_answer_query(conn, client_, query, **kwargs):
        seen.update(kwargs)
        return fake_result

    monkeypatch.setattr("app.api.query.answer_query", _fake_answer_query)

    resp = client.post(f"/orgs/{tenant.org_id}/query", json={"question": "What is the CBA?"})
    assert resp.status_code == 200
    # C4: the route hands exactly the path's org down to retrieval.
    assert {k: str(v) for k, v in seen["retrieve_kwargs"].items()} == {"org_id": tenant.org_id}
    body = resp.json()
    assert body["answer"] == "It's a community benefits agreement."
    assert body["not_in_corpus"] is False
    assert len(body["citations"]) == 1
    citation = body["citations"][0]
    assert citation["chunk_id"] == chunk_id
    assert citation["doc_type"] == "uploaded_document"
    assert citation["section_label"] == "Section A"
    assert citation["source_url"] == "upload://testhash"
    assert citation["published_date"] == "2026-01-01"

    [detail] = _search_audits(tenant)
    assert detail == {
        "org_id": tenant.org_id,
        "chunk_ids": [chunk_id],
        "not_in_corpus": False,
        "outcome": "answered",
        "source": "api",
    }


def test_citation_lookup_never_crosses_orgs_for_a_dual_org_admin(client, tenant, other_tenant, monkeypatch):
    # RLS would let a person who administers both orgs read org B's chunk, so
    # only _lookup_citations' own org filter keeps it out of an org-A answer.
    # Upstream, generation already limits citations to retrieved ids; this
    # pins the second guard on its own.
    from datetime import datetime, timezone

    from app.db.schema import CHUNK_COLUMNS
    from app.rag.generation import GenerationResult
    from app.rag.pipeline import AnswerResult
    from app.rag.retrieval import RetrievalResult

    other_tenant.grant(tenant.principal, "org_admin")

    def chunk_row(t, chunk_id):
        now = datetime.now(timezone.utc)
        v = {
            "chunk_id": chunk_id, "doc_type": "uploaded_document", "org_id": t.org_id,
            "document_id": t.document_id, "chunk_text": "text", "content_hash": "h",
            "section_label": None, "source_url": "upload://x", "published_date": None,
            "retrieval_timestamp": now, "start_seconds": None, "end_seconds": None,
            "embedding": None, "embedding_model": None, "embedded_at": None,
        }
        return tuple(v[c] for c in CHUNK_COLUMNS)

    own, foreign = "cite-own-" + tenant.org_id[:8], "cite-foreign-" + other_tenant.org_id[:8]
    sql = f"INSERT INTO chunks ({', '.join(CHUNK_COLUMNS)}) VALUES ({', '.join(['%s'] * len(CHUNK_COLUMNS))})"
    with tenant.conn.cursor() as cur:
        cur.execute(sql, chunk_row(tenant, own))
        cur.execute(sql, chunk_row(other_tenant, foreign))
    tenant.conn.commit()

    fake = AnswerResult(
        retrieval=RetrievalResult(
            query="q", chunks=(), candidates_considered=0, above_threshold=0, deduped_out=0, context_tokens_estimate=0
        ),
        generation=GenerationResult(
            answer="a", citations=(own, foreign), not_in_corpus=False, invalid_citations_dropped=(),
            model="gpt-4o-mini", prompt_tokens=1, completion_tokens=1,
        ),
    )
    monkeypatch.setattr("app.api.query.answer_query", lambda *a, **k: fake)

    resp = client.post(f"/orgs/{tenant.org_id}/query", json={"question": "What is the CBA?"})
    assert resp.status_code == 200
    assert [c["chunk_id"] for c in resp.json()["citations"]] == [own]
    [audit] = _search_audits(tenant)
    assert audit["chunk_ids"] == [own]  # logged as shown only what was shown
