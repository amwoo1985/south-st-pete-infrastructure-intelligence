"""POST /orgs/{org_id}/documents/upload — accepts a PDF/DOCX/TXT file,
hashes it, parses/chunks/embeds it as a FastAPI BackgroundTask, and
stores an idempotency ledger row in `documents` (app/api/schema.py).

Org-scoped (Phase C layer C3, DECISIONS #181): the route lives under
/orgs/{org_id}/..., gated by app.api.org_scope.require_org_admin — only
`org_admin` reaches the vault (Amber's answer #3), and every call is
locked to exactly the one org_id in the path (answer #2). RLS (migration
0008) backstops this at the database layer; this check exists for a
clean, deliberate 403 rather than relying on RLS alone.

BackgroundTasks, not a Granicus-style polling worker table (directive,
already decided): this is a one-shot job (seconds, not hours) over a
file already fully in memory, not a multi-hour recurring transcription
job — the (since-removed, DECISIONS #158) Granicus worker-table pattern
("FOR UPDATE SKIP LOCKED claiming, stale-row recovery") was written for
that different shape of problem. `documents.status` still gives this a
self-healing retry story (see below), just without a claim table.

Idempotency contract (directive, already decided), now keyed on
(org_id, file_hash) rather than file_hash alone (migration 0007 —
`documents.document_id` is the real surrogate PK; `UNIQUE(org_id,
file_hash)` is the idempotency key, so the SAME bytes uploaded by two
different orgs are two different documents, never one shared ledger row):
  - `status='completed'` for this (org_id, file_hash) -> return the
    existing record immediately, HTTP 200. No reprocessing, no new
    embedding API calls — the actual idempotency-on-hash contract, not
    just "don't crash on a duplicate" (.claude/rules/deploy.md's
    idempotency-key-and-pre-check rule).
  - `status='processing'` or `'failed'`, or no row at all -> upsert to
    `status='processing'` (clearing failure_reason), schedule the
    background job, return HTTP 202. Treating 'processing' as retry-
    eligible (not "already in flight, do nothing") is deliberate: a
    background task can die (process restart, OOM) without ever writing
    a terminal status, and there is no separate stale-row-recovery
    sweep for this one-shot job shape — the NEXT identical-hash upload
    attempt is what self-heals a stuck 'processing' row, exactly the way
    a 'failed' row already self-heals on retry.

Chunk ids are derived deterministically from org_id + file_hash +
position (app/chunking/uploaded_document.py) — so a retry reprocessing
the same bytes for the same org produces the SAME chunk_ids and upserts
cleanly via app.embeddings.pipeline.embed_and_insert_chunk's ON CONFLICT
logic, rather than duplicating rows or re-paying for chunks already
embedded.

Concurrency (api-review pre-commit finding, DECISIONS #114): the above
was originally plain check-then-act with no lock, so two requests for the
identical file_hash arriving close together could both read "no
completed row yet" and both schedule a background embedding job — a real
double OpenAI charge, since the write side alone (ON CONFLICT) doesn't
prevent the redundant API call from happening in the first place.
`upload_document()` now takes a `pg_advisory_xact_lock` keyed on
(org_id, file_hash) before its read, serializing concurrent requests for
the same file within one org; `embed_and_insert_chunk` takes the
equivalent per-chunk lock for the same reason at the chunk level, also
keyed 64-bit on (org_id, chunk_id) (app/embeddings/pipeline.py).

Why the org is in the key (Phase C layer C5, DECISIONS #181/§15): keyed on
file_hash alone, two orgs uploading identical bytes would wait on each
other's lock, and a slow response would tell one org that another
already has that file — a timing side channel. No cross-org embedding
reuse either: two orgs uploading the same bytes each pay for embedding,
on purpose (§2), since a shared cache would be the same oracle.

Background-task identity (Phase C layer C3, DECISIONS #181 — review
HIGH-2, fixed here): `_process_upload_background` used to open its own
connection with NO acting user ever set — under migration 0008's RLS,
every chunk/document write from that path would now be silently rejected
(app_actor() NULL, WITH CHECK fails). The route captures `ctx.principal`
(already verified org_admin of org_id by require_org_admin) and the
`document_id` from the upsert, and passes both into the background task,
which calls `set_acting_user` on its OWN connection (app.auth.context,
the same helper the request-scoped path uses) before any write — the
captured identity is reconstructed from values already verified at
schedule time, not re-verified from a token (the background task has no
request to read one from).

Auth (DECISIONS #169, #181): the route requires a signed-in `org_admin`
of org_id via app.api.org_scope.require_org_admin. A caller who is
org_admin of MORE than one org is still only ever scoped to the ONE
org_id in this path: the pre-check and upsert filter on org_id directly;
the completed/failed updates key on the document_id that org-scoped
upsert returned; and chunk_ids fold org_id into their hash.

Known, disclosed non-improvement (api-review pre-commit finding, this
round): sign-in does NOT reduce the route's pre-existing request-
body-buffering exposure. Starlette parses the full multipart body before
FastAPI resolves ANY dependency, authenticated or not — an unauthenticated
caller can still force this process to buffer an arbitrarily large upload
before ever reaching `get_auth_context()`/`require_org_admin()` and
getting rejected. Already disclosed below (`MAX_UPLOAD_BYTES`'s comment)
as deploy-infra's open proxy-level-limit item; this change doesn't touch
that gap either way, and nothing here should be read as claiming
otherwise.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from psycopg.types.json import Jsonb

from app.api.dependencies import get_openai_client
from app.api.org_scope import require_org_admin
from app.api.schemas import DocumentUploadResponse
from app.auth.context import AuthContext, set_acting_user
from app.auth.principal import Principal
from app.chunking.uploaded_document import EmptyDocumentError, chunk_uploaded_document
from app.db.connection import get_connection
from app.log_safety import exc_summary
from app.embeddings.pipeline import embed_and_insert_chunks

logger = logging.getLogger("api.documents")

router = APIRouter()

# Read+hash+parse all happens in memory (see module docstring — this is a
# one-shot job over a fully-buffered file, not a stream). 20MB is well
# above any realistic CBA/grant/meeting-record document (this corpus's
# real PDFs are agenda packets and grant guidelines, not multi-hundred-
# page scans) while still bounding worst-case memory/parse time for a
# single request.
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
# This check runs AFTER `file.file.read()` has already materialized the
# full upload as one in-memory bytes object, so on its own it stops
# oversized files from being parsed/chunked/embedded but does NOT stop a
# client from forcing this process to buffer an arbitrarily large request
# body first. `upload_document()` now checks the request's Content-Length
# header (when the client sends one) and rejects before ever calling
# `file.file.read()` — api-review pre-commit finding, DECISIONS #114 — which
# closes the gap for any honest client. Still NOT a substitute for a hard
# body-size limit one layer up (reverse proxy/ALB, before a request
# reaches this app at all): a client that omits Content-Length or uses
# chunked transfer-encoding bypasses the header check and still hits this
# post-read check unprotected. That proxy-level limit remains
# deploy-infra's open item, not resolved here.

_EXTENSION_TO_KIND = {".pdf": "pdf", ".docx": "docx", ".txt": "txt"}
_CONTENT_TYPE_TO_KIND = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "text/plain": "txt",
}
# The canonical content_type this app stores/trusts for each kind, once
# determined — never the client-supplied header as-is (a client can send
# an absent or generic "application/octet-stream" Content-Type; this app
# decides its own canonical value once `kind` is known).
_KIND_TO_CANONICAL_CONTENT_TYPE = {v: k for k, v in _CONTENT_TYPE_TO_KIND.items()}

# Per-org upload lock key (Phase C layer C5). hashtextextended is 64-bit
# (design §15 named the 32-bit hashtext): two different (org, file) pairs
# sharing a key would wait on each other again, reopening the timing tell.
# A prober holds the candidate file, so its hash is no secret; what blocks
# an aimed collision is the key width (~2^64 tries, versus ~2^32 for
# hashtext, which is cheap) plus needing the victim's org_id. The ':'
# separator keeps the input unambiguous.
_UPLOAD_LOCK_KEY_SQL = "hashtextextended(%s || ':' || %s, 0)"
_UPLOAD_LOCK_SQL = f"SELECT pg_advisory_xact_lock({_UPLOAD_LOCK_KEY_SQL})"

_SELECT_UPLOAD_SQL = (
    "SELECT document_id, status, original_filename, chunk_count, uploaded_at, completed_at, failure_reason "
    "FROM documents WHERE org_id = %s AND file_hash = %s"
)

# uploaded_at is deliberately NOT in the SET clause: on a retry (conflict)
# it stays at the row's original value (see module docstring — a retry is
# still "the same upload," first-seen time shouldn't reset). chunk_count/
# completed_at ARE reset to NULL here as a defensive measure — this
# branch only ever runs for 'processing'/'failed'/no-row cases (a
# 'completed' row short-circuits before reaching this statement), so
# both should already be NULL/stale, but resetting them explicitly keeps
# this statement correct even if that invariant is ever violated.
# ON CONFLICT (org_id, file_hash) (migration 0007's idempotency key, not
# the bare file_hash PK the pre-Phase-C schema had) reuses the SAME
# document_id on a retry — RETURNING always gives back the real row's
# surrogate PK, never a fresh one, so chunk_id derivation (which does not
# depend on document_id) and the chunks.document_id FK stay stable
# across retries.
_UPSERT_PROCESSING_SQL = """
INSERT INTO documents
    (org_id, file_hash, original_filename, content_type, status, failure_reason,
     chunk_count, uploaded_at, completed_at)
VALUES (%s, %s, %s, %s, 'processing', NULL, NULL, %s, NULL)
ON CONFLICT (org_id, file_hash) DO UPDATE SET
    original_filename = EXCLUDED.original_filename,
    content_type = EXCLUDED.content_type,
    status = 'processing',
    failure_reason = NULL,
    chunk_count = NULL,
    completed_at = NULL
RETURNING document_id, uploaded_at
"""

_MARK_COMPLETED_SQL = (
    "UPDATE documents SET status = 'completed', chunk_count = %s, "
    "completed_at = %s WHERE document_id = %s"
)
_MARK_FAILED_SQL = "UPDATE documents SET status = 'failed', failure_reason = %s WHERE document_id = %s"


def _audit_upload(conn, org_id: UUID, document_id, file_hash: str, status: str) -> None:
    """`doc.upload` audit row, payload exactly as DECISIONS #181/§15 names
    it. Runs inside the caller's transaction, so the audit row and the
    ledger write commit (or roll back) together."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT audit_write('doc.upload', 'document', %s, %s, %s)",
            (
                str(document_id),
                org_id,
                Jsonb(
                    {
                        "document_id": str(document_id),
                        "org_id": str(org_id),
                        "file_hash": file_hash,
                        "status": status,
                    }
                ),
            ),
        )


def _determine_kind(filename: str | None, content_type: str | None) -> str | None:
    """Extension is checked first (more reliable in practice — many
    upload clients, including curl and some browsers, send a generic or
    absent Content-Type), falling back to the client-supplied
    Content-Type header only if the filename has no recognized
    extension. Returns None (caller raises 400) if neither matches."""
    if filename:
        ext = Path(filename).suffix.lower()
        if ext in _EXTENSION_TO_KIND:
            return _EXTENSION_TO_KIND[ext]
    if content_type:
        kind = _CONTENT_TYPE_TO_KIND.get(content_type.lower())
        if kind:
            return kind
    return None


@router.post(
    "/orgs/{org_id}/documents/upload",
    response_model=DocumentUploadResponse,
    status_code=202,
)
def upload_document(
    org_id: UUID,
    request: Request,
    background_tasks: BackgroundTasks,
    response: Response,
    file: UploadFile = File(...),
    ctx: AuthContext = Depends(require_org_admin),
) -> DocumentUploadResponse:
    """Plain `def`, not `async def` (whole-branch review L3, DECISIONS
    #191): every call below is blocking psycopg, including a wait on the
    per-org advisory lock. On the event loop, a duplicate upload waiting
    on that lock froze every other request on the worker, other orgs'
    included. FastAPI runs a plain `def` route in its threadpool, so a
    wait here holds one thread, not the loop. Same reasoning as /query."""
    conn = ctx.conn
    # api-review pre-commit finding (DECISIONS #114): reject an
    # honest-Content-Length oversized request BEFORE buffering it, not
    # just after. This is a real improvement over the post-read-only
    # check below for the common case (browsers/curl send a real
    # Content-Length for a multipart upload) but is NOT a substitute for
    # a hard body-size limit one layer up (reverse proxy/ALB) — a client
    # that omits Content-Length or uses chunked transfer still reaches
    # the post-read check unprotected, which is exactly why that
    # deploy-infra follow-up (see MAX_UPLOAD_BYTES's comment below)
    # remains open, not closed by this.
    content_length = request.headers.get("content-length")
    if content_length is not None and content_length.isdigit() and int(content_length) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"File exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)}MB upload limit.",
        )

    raw_bytes = file.file.read()  # sync read: this route runs in the threadpool

    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"File exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)}MB upload limit.",
        )

    kind = _determine_kind(file.filename, file.content_type)
    if kind is None:
        raise HTTPException(
            status_code=400,
            detail="Unsupported file type — only PDF, DOCX, and TXT files are accepted.",
        )

    file_hash = hashlib.sha256(raw_bytes).hexdigest()
    filename = file.filename or f"upload.{kind}"
    content_type = _KIND_TO_CANONICAL_CONTENT_TYPE[kind]

    try:
        # Advisory lock BEFORE the read (api-review pre-commit finding,
        # DECISIONS #114): without it, two requests for the identical
        # file_hash arriving close together can both read "no completed
        # row yet" and both upsert-and-schedule a background task — a
        # real double embedding-API charge, not just a redundant DB
        # write ((org_id, chunk_id) ON CONFLICT already made the write side safe).
        # Transaction-scoped: a second request for the same (org_id,
        # file_hash) blocks here until the first's transaction commits, then reads
        # whatever state the first one just left behind. Keyed on
        # (org_id, file_hash) — see module docstring and _UPLOAD_LOCK_SQL.
        with conn.cursor() as cur:
            cur.execute(_UPLOAD_LOCK_SQL, (str(org_id), file_hash))
            cur.execute(_SELECT_UPLOAD_SQL, (org_id, file_hash))
            existing = cur.fetchone()

        previous_failure_reason: str | None = None
        if existing is not None:
            (
                document_id,
                status,
                original_filename,
                chunk_count,
                uploaded_at,
                completed_at,
                failure_reason,
            ) = existing
            if status == "completed":
                # A short-circuited re-upload is still an upload attempt by
                # a named person — audited like the processing path, same
                # payload shape, before the commit that releases the lock.
                _audit_upload(conn, org_id, document_id, file_hash, "completed")
                conn.commit()  # release the advisory lock — no more writes this request
                logger.info(
                    "upload org_id=%s file_hash=%s: already completed (%d chunks) — short-circuit, "
                    "no reprocessing",
                    org_id,
                    file_hash,
                    chunk_count,
                )
                response.status_code = 200
                return DocumentUploadResponse(
                    file_hash=file_hash,
                    status="completed",
                    original_filename=original_filename,
                    chunk_count=chunk_count,
                    uploaded_at=uploaded_at,
                    completed_at=completed_at,
                )
            # status in ('processing', 'failed') -> retry-eligible, falls
            # through to the upsert-and-reprocess path below exactly like
            # a brand-new file_hash (see module docstring). If the prior
            # attempt failed, surface why in the response below rather
            # than silently discarding a reason that was already
            # captured and stored (.claude/rules/data.md fail-loud
            # spirit, applied at the user-facing layer).
            if status == "failed":
                previous_failure_reason = failure_reason

        with conn.cursor() as cur:
            cur.execute(
                _UPSERT_PROCESSING_SQL,
                (org_id, file_hash, filename, content_type, datetime.now(timezone.utc)),
            )
            document_id, uploaded_at = cur.fetchone()
        _audit_upload(conn, org_id, document_id, file_hash, "processing")
        conn.commit()
    except Exception as exc:
        try:
            conn.rollback()
        except Exception as rollback_exc:
            logger.error(
                "upload org_id=%s file_hash=%s: rollback failed after pre-check/upsert error: %s",
                org_id,
                file_hash,
                exc_summary(rollback_exc),
            )
        logger.error(
            "upload org_id=%s file_hash=%s: database error during pre-check/upsert: %s",
            org_id,
            file_hash,
            exc_summary(exc),
        )
        raise HTTPException(
            status_code=500,
            detail="An internal error occurred. Please try again later.",
        ) from exc

    background_tasks.add_task(
        _process_upload_background,
        org_id,
        ctx.principal,
        document_id,
        file_hash,
        raw_bytes,
        filename,
        kind,
    )

    response.status_code = 202
    return DocumentUploadResponse(
        file_hash=file_hash,
        status="processing",
        original_filename=filename,
        chunk_count=None,
        uploaded_at=uploaded_at,
        completed_at=None,
        previous_failure_reason=previous_failure_reason,
    )


# What a client sees as failure_reason (DECISIONS #193). Never exception
# text: a database error's DETAIL line carries key values, and an exception
# from deeper down may quote rows or internals. The full exception goes to
# the server log only. Plain, translatable sentences.
FAILURE_UNREADABLE = "The file could not be read. Check that it is a valid PDF, Word or text file."
FAILURE_NO_TEXT = "The file has no readable text."
FAILURE_PARTIAL = (
    "Some parts of the file could not be processed. Upload the same file again to retry them. "
    "If it keeps happening, contact the person who runs this service."
)
FAILURE_INTERNAL = (
    "Something went wrong while processing the file. Upload the same file again to retry. "
    "If it keeps happening, contact the person who runs this service."
)


class _PartialEmbedFailure(RuntimeError):
    """Some chunks failed to embed or insert; a retry redoes only those."""


def _public_failure_reason(stage: str, exc: BaseException) -> str:
    if stage == "reading":
        return FAILURE_NO_TEXT if isinstance(exc, EmptyDocumentError) else FAILURE_UNREADABLE
    if isinstance(exc, _PartialEmbedFailure):
        return FAILURE_PARTIAL
    return FAILURE_INTERNAL


def _process_upload_background(
    org_id: UUID,
    principal: Principal,
    document_id,
    file_hash: str,
    raw_bytes: bytes,
    filename: str,
    kind: str,
) -> None:
    """Runs after the HTTP response is already sent (FastAPI
    BackgroundTasks). Owns its OWN DB connection — never reuses the
    request-scoped one from upload_document(), since that connection is
    closed by get_auth_context()'s generator teardown once the request cycle
    ends, and this task's lifetime is not guaranteed to nest inside that
    teardown. The OpenAI client IS safely reused (see
    app/api/dependencies.py's module-level singleton reasoning).

    Identity (Phase C layer C3, review HIGH-2, fixed here): calls
    set_acting_user(conn, principal) on this own connection BEFORE any
    write — without it, migration 0008's RLS would reject every chunk/
    document INSERT from this path outright (no acting user -> app_actor()
    NULL -> WITH CHECK false). `principal` is the SAME one
    require_org_admin already verified is org_admin of org_id at schedule
    time; this is a direct reconstruction of that already-proven identity,
    not a fresh, unverified claim.

    Best-effort cleanup on failure (.claude/rules/data.md): rolls back the
    open transaction, then makes its own separate best-effort attempt to
    persist status='failed' with a real failure_reason — this is what
    makes a stuck row self-heal on the next identical-hash retry (see
    module docstring). A failure in that second attempt is logged, never
    allowed to raise past this function (it already runs off the request
    thread; an uncaught exception here would only be silently swallowed
    by Starlette's background-task runner, not surfaced anywhere useful)."""
    conn = get_connection()
    client = get_openai_client()
    stage = "starting"
    try:
        set_acting_user(conn, principal)
        stage = "reading"
        chunks = chunk_uploaded_document(
            raw_bytes, filename=filename, file_hash=file_hash, kind=kind, org_id=str(org_id)
        )
        stage = "embedding"
        result = embed_and_insert_chunks(
            conn, client, chunks, org_id=str(org_id), document_id=str(document_id)
        )
        if result.failed:
            # Fail loud rather than silently marking 'completed' with a
            # partial corpus (.claude/rules/data.md) — e.g. a single
            # pathological paragraph over the embeddings API's 24,000-
            # char ceiling (app/embeddings/client.py's
            # EmbeddingInputTooLargeError) would land here. The
            # successfully-inserted chunks from this pass are NOT rolled
            # back (embed_and_insert_chunk already committed each one
            # individually) — a retry will skip them (idempotent,
            # deterministic chunk_ids) and only re-attempt the failures.
            raise _PartialEmbedFailure(
                f"{result.failed}/{result.total} chunk(s) failed to embed/insert "
                f"(failed_chunk_ids={result.failed_chunk_ids})"
            )

        stage = "completing"
        with conn.cursor() as cur:
            cur.execute(_MARK_COMPLETED_SQL, (len(chunks), datetime.now(timezone.utc), document_id))
            # Under RLS a vanished/foreign row (e.g. the uploader's
            # org_admin membership was revoked mid-task) matches zero rows
            # silently — never log "completed" for an update that didn't land.
            if cur.rowcount != 1:
                raise RuntimeError(f"completion update matched {cur.rowcount} documents rows, expected 1")
        conn.commit()
        logger.info(
            "upload org_id=%s file_hash=%s: completed, %d chunk(s)", org_id, file_hash, len(chunks)
        )
    except Exception as exc:
        try:
            conn.rollback()
        except Exception as rollback_exc:
            logger.error(
                "upload org_id=%s file_hash=%s: rollback failed after processing failure: %s",
                org_id,
                file_hash,
                exc_summary(rollback_exc),
            )
        failure_reason = _public_failure_reason(stage, exc)
        logger.error(
            "upload org_id=%s file_hash=%s: processing failed while %s: %s",
            org_id, file_hash, stage, exc_summary(exc),
        )
        try:
            with conn.cursor() as cur:
                cur.execute(_MARK_FAILED_SQL, (failure_reason, document_id))
                if cur.rowcount != 1:
                    raise RuntimeError(f"failure update matched {cur.rowcount} documents rows, expected 1")
            conn.commit()
        except Exception as mark_failed_exc:
            logger.error(
                "upload org_id=%s file_hash=%s: failed to persist failure status (row may be "
                "stuck at 'processing' until the next identical-hash retry re-upserts "
                "it): %s",
                org_id,
                file_hash,
                exc_summary(mark_failed_exc),
            )
    finally:
        conn.close()
