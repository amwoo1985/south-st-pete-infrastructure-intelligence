"""Shared org-scoping dependency for the document vault's routes
(/orgs/{org_id}/documents/upload, /orgs/{org_id}/query,
/orgs/{org_id}/sources/{doc_id} — Phase C layer C3, DECISIONS #181).

Every vault route requires the caller be `org_admin` of EXACTLY the
org_id in the path — not the 5-role membership set admin.py's own
`_require_member` uses for the admin/membership routes, and not an active
support grant either (Amber's answers #1 and #3, #181). This is checked
here, in Python, as a clean, deliberate 403 BEFORE any vault read/write is
attempted — not left to migration 0008's RLS policy alone to discover by
returning an empty result. Both layers independently enforce the same
rule (the design's stated two-layers-both-required posture, DECISIONS
#181/§15): this module is the first (an explicit, intentional refusal);
RLS is the second (a backstop against a future route that forgets to call
this).

What this check does NOT do on its own: it proves the caller administers
org_id, not that the rows a route then reads are only org_id's. RLS (0008)
allows every org the caller administers, so for a person who is org_admin
of more than one org, each route's own SQL carries the explicit
`org_id = %s` that keeps it to exactly the org in the path (Amber's answer
#2): upload's pre-check/upsert, /sources' point lookup, and /query's
retrieval and citation lookup (app/rag/retrieval.py, Phase C layer C4).
"""

from __future__ import annotations

from uuid import UUID

from fastapi import Depends, HTTPException, status

from app.auth.context import AuthContext, get_auth_context

_NOT_ALLOWED = "You aren't allowed to do that."


def require_org_admin(org_id: UUID, ctx: AuthContext = Depends(get_auth_context)) -> AuthContext:
    """FastAPI dependency: `org_id` is bound from the path parameter of
    the same name. Raises 403 — the same uniform refusal admin.py's own
    routes use — for a non-member, a member who isn't org_admin, an
    active support grant, or an org_id that doesn't exist at all (the
    database can't tell those apart and neither does this check, so a
    signed-in stranger can't use this to learn which orgs exist)."""
    with ctx.conn.cursor() as cur:
        cur.execute(
            "SELECT app_is_member(%s, %s, ARRAY['org_admin'])",
            (org_id, ctx.principal.user_id),
        )
        allowed = cur.fetchone()[0]
    ctx.conn.commit()
    if not allowed:
        raise HTTPException(status.HTTP_403_FORBIDDEN, _NOT_ALLOWED)
    return ctx
