"""``documents`` column list — the per-org idempotency ledger for
POST /documents/upload (app/api/documents.py). The DDL lives in the
ordered migrations under app/db/migrations/ (DECISIONS #160); the table
was renamed from ``document_uploads`` to ``documents`` in migration 0007
(Phase C, layer C1, DECISIONS #181).

One row per (org_id, file_hash) pair, never per upload attempt — this is
what makes the upload endpoint's idempotency-on-hash contract a DB-enforced
fact (UNIQUE (org_id, file_hash), migration 0007), not just an
application-level convention. file_hash alone is no longer unique: the
same bytes uploaded by two different orgs are two different documents
(the bare file_hash PRIMARY KEY this replaced would have silently linked
them — §2/§15 of the local design plan).
"""

from __future__ import annotations


# Explicit column list, reused by every INSERT/SELECT/UPDATE this module
# and app/api/documents.py write — .claude/rules/data.md bars `SELECT *`.
#
# Column <-> concept mapping:
#   document_id           <- surrogate PRIMARY KEY, DEFAULT gen_random_uuid()
#                           (migration 0007). The real identity column now;
#                           listed first as this table's identity/
#                           attribution column, ahead of file_hash.
#   org_id                 <- the owning organization (migration 0007,
#                           NOT NULL, REFERENCES organizations). Part of
#                           the UNIQUE (org_id, file_hash) pair below.
#   file_hash             <- sha256 hex digest of the raw uploaded bytes;
#                           the natural idempotency key WITHIN one org
#                           (same org + same bytes -> same row, regardless
#                           of upload attempt count or filename). No longer
#                           globally unique on its own — see module
#                           docstring.
#   original_filename     <- the client-supplied filename, for a human-
#                           readable /documents/upload response; not
#                           part of the identity key (a re-upload of the
#                           same bytes under a different filename is
#                           still the same document).
#   content_type           <- canonical mime string this app assigned
#                           after validating kind (pdf/docx/txt) —
#                           app/api/documents.py's own determination, not
#                           blindly trusted from the client's
#                           Content-Type header.
#   status                  <- 'processing' | 'completed' | 'failed'
#   failure_reason           <- NULL unless status='failed'; never left
#                           silently stuck (.claude/rules/data.md
#                           fail-loud, applied to this pipeline).
#   chunk_count               <- NULL until status='completed'
#   uploaded_at                <- when this (org_id, file_hash) pair was
#                           FIRST recorded (not touched on a retry's
#                           upsert — see app/api/documents.py's
#                           _UPSERT_PROCESSING_SQL)
#   completed_at                <- NULL until status='completed'
DOCUMENT_COLUMNS: tuple[str, ...] = (
    "document_id",
    "org_id",
    "file_hash",
    "original_filename",
    "content_type",
    "status",
    "failure_reason",
    "chunk_count",
    "uploaded_at",
    "completed_at",
)
