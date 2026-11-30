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

Known, stated limitation carried by this layer alone (closed by C4): this
check proves the caller administers org_id — it does NOT yet prove that a
query/upload touching `chunks`/`documents` is restricted to ONLY that
org_id's rows if the caller happens to administer more than one org. RLS
(migration 0008) already stops any OTHER org's rows from being visible at
all, but a caller who is `org_admin` of both org_id and some other org Y
would, until C4 adds retrieve()'s own explicit `WHERE org_id = %s`, see a
`/query` answer potentially pooling chunks from every org they administer
rather than exactly the one named in the URL — Amber's answer #2 (#181:
"one org per request, always") is not fully closed until C4 lands. Noted
here rather than silently assumed fixed.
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
