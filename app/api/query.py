"""POST /query — wraps app.rag.pipeline.answer_query. This module's main
job is the exception -> HTTP status mapping below: every typed exception
answer_query()/retrieve()/generate_answer() can raise gets a deliberate,
distinct status code, never folded into a bare 500 (see each except
clause's comment for the reasoning) — with ONE deliberate exception to
"every exception maps to an HTTPException", see UngroundedAnswerError
below. Internal exception text/API details are never put in a response
body — every HTTPException detail below is a static string; the real
exception is only ever logged server-side.

Ordering note: UngroundedAnswerError is caught BEFORE its parent class
GenerationValidationError (Python matches the first applicable except
clause in source order, and except clauses for a subclass must precede
the parent's or the parent's clause would shadow it). Every other clause
here is a sibling exception type (EmbeddingInputTooLargeError vs
EmbeddingValidationError vs the openai.* family), so their relative order
doesn't affect correctness — they're ordered instead by response-code
severity for readability. The openai.OpenAIError catch-all must come
after openai.RateLimitError/APITimeoutError/APIConnectionError, since
those are all its subclasses.

UngroundedAnswerError -> clean QueryResponse, NOT 502 (DECISIONS #144):
this used to map to HTTP 502 like every other upstream-contract
violation. DECISIONS #143 (rag-pipeline) reworded the corrective-retry
prompt to push harder against a premature not_in_corpus concession,
which changed what exhaustion of that retry can mean — it's no longer
only "something is broken," it can now also mean "genuinely tried hard
and still couldn't produce a citation the code trusts." A 502 also
implicitly invites "try again," which is not an honest suggestion here —
generation runs at GENERATION_TEMPERATURE=0 and DECISIONS #143 reproduced
this exact failure mode as deterministic for a fixed query, so retrying
would reproduce the same outcome. `.claude/rules/rag.md` is explicit that
an unanswerable question gets a response that "says so explicitly," not
an error page — so this returns `not_in_corpus=True`, not an
HTTPException.

Deliberately NOT the same text as `generate_answer()`'s own
NOT_IN_CORPUS_ANSWER (api-review pre-commit finding, this round): that
string means retrieve() found NOTHING above the relevance threshold —
zero candidate chunks. This path is different — retrieve() DID find
candidates, the model just couldn't produce a citation the code trusts
after a real corrective retry, and DECISIONS #143 disclosed its own
residual gaps in that trust check (a short-answer edge case in the
citation-overlap heuristic, no stemming). Byte-identical text here would
make a genuinely-answerable question that trips that heuristic edge case
read exactly like "the records are silent on this" — a false negative
with no way for anyone (Amber included) to tell the two apart without
grepping server logs. `_UNGROUNDED_ANSWER` below is a separate, honest
string: still calm and non-alarming (no 502, no "error" framing), but
says "inconclusive," not "not covered" — a real distinction a careful
reader can act on (e.g. try rephrasing, the same fix that resolved
DECISIONS #143's own root-cause case). Server-side visibility is
unchanged either way: still logged at ERROR below (and again inside
generate_answer() itself).
"""

from __future__ import annotations

import logging
import uuid
from uuid import UUID

import openai
import psycopg
from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb

from app.api.dependencies import get_openai_client
from app.api.org_scope import require_org_admin
from app.auth.context import AuthContext
from app.api.schemas import Citation, QueryRequest, QueryResponse
from app.embeddings.client import EmbeddingInputTooLargeError, EmbeddingValidationError
from app.rag.generation import GenerationValidationError, UngroundedAnswerError
from app.rag.pipeline import answer_query
from app.log_safety import exc_summary

# See module docstring's UngroundedAnswerError section for why this is
# its own string, not app.rag.generation.NOT_IN_CORPUS_ANSWER.
_UNGROUNDED_ANSWER = (
    "This system found material that might be related to this question, but "
    "could not produce a source citation it trusts enough to answer "
    "confidently. This is inconclusive, not a confirmation that the records "
    "are silent on this topic — try rephrasing the question."
)

logger = logging.getLogger("api.query")

router = APIRouter()

# Explicit column list, no SELECT * (.claude/rules/data.md) — only what
# Citation (app/api/schemas.py) actually needs.
_CITATION_COLUMNS = ("chunk_id", "doc_type", "section_label", "source_url", "published_date")


@router.post("/orgs/{org_id}/query", response_model=QueryResponse)
def query(
    org_id: UUID,
    req: QueryRequest,
    ctx: AuthContext = Depends(require_org_admin),
    client: openai.OpenAI = Depends(get_openai_client),
) -> QueryResponse:
    """Sync route (no `async def`): every call in the chain below —
    psycopg, the OpenAI SDK's sync client — is itself synchronous, so
    there is nothing to `await`. FastAPI runs a sync `def` route in a
    worker thread automatically, which is the correct behavior here
    rather than wrapping already-sync calls in async machinery that buys
    nothing.

    Org-scoped (Phase C layers C3/C4, DECISIONS #181): gated by
    app.api.org_scope.require_org_admin, so only org_id's own org_admin
    reaches this, and org_id is passed down to retrieve() (filter before
    rank) and to the citation lookup — exactly one org per request
    (Amber's answer #2), even for a person who administers several."""
    conn = ctx.conn
    # What retrieval read, captured before generation runs, so a failure
    # after retrieval still audits the chunks that were read and sent to
    # the model provider (DECISIONS #187). Empty if retrieval never finished.
    retrieved: list[str] = []

    def _record_retrieved(retrieval) -> None:
        retrieved[:] = [c.chunk_id for c in retrieval.chunks]

    try:
        result = answer_query(
            conn,
            client,
            req.question,
            retrieve_kwargs={"org_id": org_id},
            on_retrieved=_record_retrieved,
        )
    except UngroundedAnswerError as exc:
        # Exhausted the bounded corrective retry (DECISIONS #143) without
        # ever producing a citation the code trusts. See module docstring
        # for why this returns not_in_corpus=True instead of a 502, and
        # why the answer text is `_UNGROUNDED_ANSWER` (this module), NOT
        # generate_answer()'s own NOT_IN_CORPUS_ANSWER — a real zero-
        # retrieval miss and "found something, couldn't trust a citation
        # for it" are different situations and must not read identically.
        # Logged at ERROR (unchanged) so this is still visible server-side
        # even though the client sees a calm, non-error answer shape.
        logger.error(
            "query org_id=%s (%d-char question): ungrounded-answer contract violation after exhausted "
            "corrective retries — returning not_in_corpus=True with the "
            "distinct 'inconclusive' wording, not a 502 (DECISIONS #144): %s",
            org_id,
            len(req.question),
            # Type only: the message quotes the model's raw output, which
            # quotes the org's documents (DECISIONS #193).
            type(exc).__name__,
        )
        # Still a search by a named person — audited the same as any
        # other completed /query, just with nothing cited.
        try:
            _audit_search(conn, org_id, retrieved, not_in_corpus=True, outcome="ungrounded")
            conn.commit()
        except Exception as audit_exc:
            _raise_audit_failure(conn, org_id, audit_exc, retrieved)
        return QueryResponse(answer=_UNGROUNDED_ANSWER, citations=[], not_in_corpus=True)
    except GenerationValidationError as exc:
        # Chat completion response wasn't valid JSON / didn't match the
        # required shape — same upstream-contract-violation family as
        # above, just a different failure point in generation.
        logger.error(
            "query org_id=%s (%d-char question): generation output validation failed: %s",
            org_id,
            len(req.question),
            type(exc).__name__,  # type only: the message quotes model output (#193)
        )
        _audit_failed_search(conn, org_id, 502, retrieved)
        raise HTTPException(
            status_code=502,
            detail="The language model returned an invalid response. Please try again.",
        ) from exc
    except EmbeddingValidationError as exc:
        # Embeddings API returned a malformed response shape — same
        # "upstream sent something we can't trust" family, different
        # upstream call.
        logger.error("query org_id=%s (%d-char question): embedding response validation failed: %s", org_id, len(req.question), exc)
        _audit_failed_search(conn, org_id, 502, retrieved)
        raise HTTPException(
            status_code=502,
            detail="The embedding service returned an invalid response. Please try again.",
        ) from exc
    except EmbeddingInputTooLargeError as exc:
        # This one IS the client's fault (their question text was too
        # long to embed) — 400, not 502/500.
        logger.warning("query org_id=%s (%d-char question): question too long to embed: %s", org_id, len(req.question), exc)
        _audit_failed_search(conn, org_id, 400, retrieved)
        raise HTTPException(
            status_code=400,
            detail="Question is too long to process. Please shorten it and try again.",
        ) from exc
    except openai.RateLimitError as exc:
        # answer_query()'s own retry/backoff already ran and exhausted
        # its attempts before this reached us.
        logger.warning("query org_id=%s (%d-char question): rate limited after retries exhausted: %s", org_id, len(req.question), exc)
        _audit_failed_search(conn, org_id, 429, retrieved)
        raise HTTPException(
            status_code=429,
            detail="The service is currently rate-limited. Please try again shortly.",
        ) from exc
    except (openai.APITimeoutError, openai.APIConnectionError) as exc:
        logger.error(
            "query org_id=%s (%d-char question): upstream timeout/connection failure after retries exhausted: %s",
            org_id,
            len(req.question),
            exc,
        )
        _audit_failed_search(conn, org_id, 504, retrieved)
        raise HTTPException(
            status_code=504,
            detail="The request to the language model timed out. Please try again.",
        ) from exc
    except openai.OpenAIError as exc:
        # Anything else from the OpenAI SDK (auth failure, a malformed
        # request on THIS app's side, etc) — a config/programming problem
        # on this app's side, not the end user's; generic message,
        # full detail logged server-side only.
        logger.error("query org_id=%s (%d-char question): unexpected OpenAI error: %s", org_id, len(req.question), exc)
        _audit_failed_search(conn, org_id, 500, retrieved)
        raise HTTPException(
            status_code=500,
            detail="An internal error occurred. Please try again later.",
        ) from exc
    except psycopg.Error as exc:
        # Before the catch-all: logger.exception's traceback would print the
        # error's DETAIL line (DECISIONS #193).
        logger.error("query org_id=%s (%d-char question): database error: %s", org_id, len(req.question), exc_summary(exc))
        _audit_failed_search(conn, org_id, 500, retrieved)
        raise HTTPException(
            status_code=500,
            detail="An internal error occurred. Please try again later.",
        ) from exc
    except Exception:
        logger.exception("query org_id=%s (%d-char question): unexpected error", org_id, len(req.question))
        _audit_failed_search(conn, org_id, 500, retrieved)
        raise HTTPException(
            status_code=500,
            detail="An internal error occurred. Please try again later.",
        )

    retrieved_ids = [c.chunk_id for c in result.retrieval.chunks]
    try:
        citations = _lookup_citations(conn, result.generation.citations, org_id)
        _audit_search(conn, org_id, retrieved_ids, result.generation.not_in_corpus, outcome="answered")
        conn.commit()
    except Exception as audit_exc:
        _raise_audit_failure(conn, org_id, audit_exc, retrieved_ids)
    return QueryResponse(
        answer=result.generation.answer,
        citations=citations,
        not_in_corpus=result.generation.not_in_corpus,
    )


def _audit_search(conn, org_id: UUID, chunk_ids, not_in_corpus: bool, *, outcome: str) -> None:
    """`query.search` audit row (Phase C layer C3, DECISIONS #181/§15's
    named payload, plus `outcome`). Written for EVERY search attempt that
    got past the org check, failed ones included: a failure after
    retrieval has still read org content and may have sent it to the model
    provider. The question text is deliberately NOT stored
    (data-minimization judgment call: a question may contain draft
    content). `chunk_ids` is the RETRIEVED set (DECISIONS #187): every
    chunk this search read and handed to the model provider, cited or
    not, in retrieval rank order. Not the cited set: that would under-
    record what left the database. object_id is a fresh UUID per search:
    there is no persistent search object to point at.

    outcome: "answered", "ungrounded", or the HTTP status of a refusal."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT audit_write('query.search', 'search', %s, %s, %s)",
            (
                str(uuid.uuid4()),
                org_id,
                Jsonb(
                    {
                        "org_id": str(org_id),
                        "chunk_ids": list(chunk_ids),
                        "not_in_corpus": not_in_corpus,
                        "outcome": outcome,
                    }
                ),
            ),
        )


def _audit_failed_search(conn, org_id: UUID, status_code: int, chunk_ids=()) -> None:
    """Best-effort audit for a search that is already being refused with an
    error: no content goes back to the caller either way, so a failure here
    is logged loudly rather than replacing the original error."""
    try:
        conn.rollback()
        _audit_search(conn, org_id, chunk_ids, not_in_corpus=False, outcome=str(status_code))
        conn.commit()
    except Exception as exc:
        logger.error("query org_id=%s: failed to audit a refused search (%d): %s", org_id, status_code, exc_summary(exc))
        try:
            conn.rollback()
        except Exception:
            pass


def _raise_audit_failure(conn, org_id: UUID, exc: Exception, chunk_ids):
    """Fail closed: no answer leaves without its audit row. Same generic
    500 shape as every other error in this module.

    Retrieval already read `chunk_ids` and sent them to the model provider,
    so the withheld search still gets a best-effort `outcome="500"` row
    (DECISIONS #187); if that write fails too, it is only logged."""
    logger.error("query org_id=%s: audit/citation write failed, withholding answer: %s", org_id, exc_summary(exc))
    _audit_failed_search(conn, org_id, 500, chunk_ids)
    raise HTTPException(
        status_code=500,
        detail="An internal error occurred. Please try again later.",
    ) from exc


def _lookup_citations(conn, chunk_ids: tuple[str, ...], org_id: UUID) -> list[Citation]:
    """Looks up full attribution for each cited chunk_id so the client
    gets it in one round-trip (orchestrator's directive) rather than a
    bare chunk_id list. Preserves `chunk_ids`' own order (the model's
    citation order), not whatever order the DB happens to return rows in.
    """
    if not chunk_ids:
        return []

    placeholders = ", ".join(["%s"] * len(chunk_ids))
    # Same single-org filter as retrieval (C4): the cited ids came from this
    # org's pool, and the lookup can't widen past it either.
    sql = (
        f"SELECT {', '.join(_CITATION_COLUMNS)} FROM chunks "
        f"WHERE org_id = %s AND chunk_id IN ({placeholders})"
    )
    with conn.cursor() as cur:
        cur.execute(sql, (org_id, *chunk_ids))
        rows = cur.fetchall()

    by_chunk_id = {row[0]: row for row in rows}
    citations: list[Citation] = []
    for chunk_id in chunk_ids:
        row = by_chunk_id.get(chunk_id)
        if row is None:
            # Should not happen — these chunk_ids came from retrieve()'s
            # own read of `chunks` moments earlier in this same request —
            # but a concurrent delete between then and now isn't
            # impossible. Log and skip rather than 500ing a response that
            # otherwise has a real, valid answer.
            logger.warning(
                "query: cited chunk_id=%s not found in chunks at citation-lookup "
                "time (skipped from response)",
                chunk_id,
            )
            continue
        _, doc_type, section_label, source_url, published_date = row
        citations.append(
            Citation(
                chunk_id=chunk_id,
                doc_type=doc_type,
                section_label=section_label,
                source_url=source_url,
                published_date=published_date,
            )
        )
    return citations
