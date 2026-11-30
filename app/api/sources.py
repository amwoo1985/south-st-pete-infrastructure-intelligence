"""GET /orgs/{org_id}/sources/{doc_id} — doc_id IS chunk_id (decided
already, per the orchestrator's directive; not re-derived here). Returns
a chunks-table row minus its embedding vector (no reason to ship 1536
floats to a client) — explicit column list, never SELECT *
(.claude/rules/data.md).

Org-scoped (Phase C layer C3, DECISIONS #181): gated by
app.api.org_scope.require_org_admin, AND the SELECT itself now filters on
`AND org_id = %s` — unlike /query (whose ranked-search SQL still needs
layer C4's work), this is a single point lookup by chunk_id, so adding the
org_id filter here costs nothing and fully closes the "org_admin of
several orgs" gap for this one route today, not deferred.

A chunk_id belonging to a DIFFERENT org than the one in the path returns
404 (the same as a chunk_id that doesn't exist at all) — never 403, which
would confirm existence to someone probing chunk_ids for an org they
don't administer (design doc §3.3's explicit leak-test requirement).
"""

from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb

from app.api.org_scope import require_org_admin
from app.auth.context import AuthContext
from app.api.schemas import SourceRecordResponse
from app.db.schema import CHUNK_COLUMNS

logger = logging.getLogger("api.sources")

router = APIRouter()

_SOURCE_COLUMNS = tuple(c for c in CHUNK_COLUMNS if c != "embedding")
_SELECT_SQL = f"SELECT {', '.join(_SOURCE_COLUMNS)} FROM chunks WHERE chunk_id = %s AND org_id = %s"


@router.get("/orgs/{org_id}/sources/{doc_id}", response_model=SourceRecordResponse)
def get_source(
    org_id: UUID, doc_id: str, ctx: AuthContext = Depends(require_org_admin)
) -> SourceRecordResponse:
    conn = ctx.conn
    # api-review pre-commit finding (DECISIONS #114): this query previously
    # had no exception handling at all, unlike every other route in this
    # layer — a DB error fell through to Starlette's default handler,
    # which returns plain text, not this API's usual {"detail": ...} JSON
    # shape, and logs generically instead of through this module's logger.
    try:
        with conn.cursor() as cur:
            cur.execute(_SELECT_SQL, (doc_id, org_id))
            row = cur.fetchone()
    except Exception as exc:
        logger.error("sources lookup doc_id=%r org_id=%s: database error: %s", doc_id, org_id, exc)
        raise HTTPException(
            status_code=500,
            detail="An internal error occurred. Please try again later.",
        ) from exc

    if row is None:
        raise HTTPException(status_code=404, detail=f"No source found for doc_id={doc_id!r}")

    record = dict(zip(_SOURCE_COLUMNS, row))
    # `doc.view` audit (DECISIONS #181/§15), success only — a 404 above
    # never writes one. object_id is the chunk actually viewed; the
    # payload names its parent document, per §15's shape. Fails closed: if
    # the audit row can't be written, the content isn't returned.
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT audit_write('doc.view', 'chunk', %s, %s, %s)",
                (
                    doc_id,
                    org_id,
                    Jsonb({"document_id": str(record["document_id"]), "org_id": str(org_id)}),
                ),
            )
        conn.commit()
    except Exception as exc:
        logger.error("sources doc_id=%r org_id=%s: audit write failed, withholding record: %s", doc_id, org_id, exc)
        try:
            conn.rollback()
        except Exception:
            pass
        raise HTTPException(
            status_code=500,
            detail="An internal error occurred. Please try again later.",
        ) from exc

    return SourceRecordResponse(**record)
