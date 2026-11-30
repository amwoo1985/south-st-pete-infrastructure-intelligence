"""Phase C acceptance: cross-org leak tests (layer C6, DECISIONS #181,
design §3.3/§15).

Every identity here acts through a real `app_runtime` login (the deployed
API's role), so each case exercises BOTH layers: the route guard
(app.api.org_scope.require_org_admin) and migration 0008's RLS. Locally,
get_connection() is a superuser that bypasses RLS (DECISIONS #183), which is
why `act_as` below never uses it.

Each refusal case also asserts its identity is real (the membership, grant
or platform-admin flag actually exists), so a refusal can't pass just
because the setup silently failed to create anyone.

Covered elsewhere, not repeated here:
- /sources returns 404 for another org's chunk, including for a dual-org
  admin: tests/api/test_sources.py
- the background upload commits under RLS: tests/api/test_documents.py
- identical uploads across orgs don't wait on each other's lock:
  tests/api/test_documents.py (C5)
- an unidentified app_runtime connection sees nothing:
  tests/db/test_vault_rls.py

Out of scope until Phase D: §3.3's "an expired assignment loses access on
the next request" (assignments don't exist yet).
"""

from __future__ import annotations

import ast
import hashlib
import random
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import psycopg
import pytest

from app.api.main import app
from app.auth.context import AuthContext, get_auth_context
from app.db.schema import CHUNK_COLUMNS
from app.embeddings.client import EMBEDDING_DIMENSIONS
from app.rag.retrieval import CANDIDATE_POOL_SIZE, fetch_candidates

_VAULT_PATHS = {
    "/orgs/{org_id}/documents/upload",
    "/orgs/{org_id}/query",
    "/orgs/{org_id}/sources/{doc_id}",
}


def _vector(seed: int) -> list[float]:
    rng = random.Random(seed)
    v = [rng.gauss(0, 1) for _ in range(EMBEDDING_DIMENSIONS)]
    n = sum(x * x for x in v) ** 0.5
    return [x / n for x in v]


def _seed_chunk(tenant, chunk_id: str, embedding, text: str) -> None:
    now = datetime.now(timezone.utc)
    values = {
        "chunk_id": chunk_id, "doc_type": "uploaded_document", "org_id": tenant.org_id,
        "document_id": tenant.document_id, "chunk_text": text, "content_hash": "h",
        "section_label": None, "source_url": f"upload://{tenant.org_id}/leak", "published_date": None,
        "retrieval_timestamp": now, "start_seconds": None, "end_seconds": None,
        "embedding": embedding, "embedding_model": "synthetic", "embedded_at": now,
    }
    sql = f"INSERT INTO chunks ({', '.join(CHUNK_COLUMNS)}) VALUES ({', '.join(['%s'] * len(CHUNK_COLUMNS))})"
    with tenant.conn.cursor() as cur:
        cur.execute(sql, tuple(values[c] for c in CHUNK_COLUMNS))
    tenant.conn.commit()


@pytest.fixture
def act_as(tenant):
    """Signs requests in as `principal` on a real app_runtime connection
    (replacing tests/api/conftest.py's default org_admin, which that
    fixture's own teardown removes)."""

    def _act(principal):
        def ctx():
            conn = tenant.runtime_connection(principal)
            try:
                yield AuthContext(principal=principal, conn=conn)
            finally:
                conn.close()

        app.dependency_overrides[get_auth_context] = ctx

    return _act


# --- §3.3: org B asks org A's exact question ----------------------------------


def test_org_b_asking_org_a_exact_question_gets_not_in_corpus(
    client, tenant, other_tenant, act_as, mock_openai_client, monkeypatch
):
    secret = "Org A's confidential budget narrative for the food pantry grant."
    v = _vector(1)
    chunk_id = f"leak-a-{tenant.org_id[:8]}"
    _seed_chunk(tenant, chunk_id, v, secret)

    # Control: org A's own pool has the chunk, so the vector really matches.
    conn_a = tenant.runtime_connection()
    try:
        assert [r[0] for r in fetch_candidates(conn_a, v, tenant.org_id, CANDIDATE_POOL_SIZE)] == [chunk_id]
    finally:
        conn_a.close()

    # At the SQL result: B's pool for its own org has no A rows, and even
    # naming A's org_id directly, RLS gives B nothing.
    conn_b = other_tenant.runtime_connection()
    try:
        assert fetch_candidates(conn_b, v, other_tenant.org_id, CANDIDATE_POOL_SIZE) == []
        assert fetch_candidates(conn_b, v, tenant.org_id, CANDIDATE_POOL_SIZE) == []
    finally:
        conn_b.close()

    # Through the route: B gets not_in_corpus, and the model is never called
    # (nothing reached a prompt).
    monkeypatch.setattr("app.rag.retrieval.get_embedding", lambda client_, text: v)
    act_as(other_tenant.principal)
    resp = client.post(f"/orgs/{other_tenant.org_id}/query", json={"question": "What is in the budget narrative?"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["not_in_corpus"] is True
    assert body["citations"] == []
    assert "confidential" not in resp.text
    mock_openai_client.chat.completions.create.assert_not_called()


# --- §3.3: identical bytes uploaded by two orgs -------------------------------


def test_identical_bytes_from_two_orgs_make_two_independent_sets(
    client, tenant, other_tenant, act_as, mock_openai_client, monkeypatch
):
    from tests.conftest import _runtime_connect

    # The real background task, on an unidentified app_runtime connection
    # (as deployed), so its writes only pass RLS via its own identity.
    monkeypatch.setattr("app.api.documents.get_connection", lambda: _runtime_connect(tenant._runtime_password))
    mock_openai_client.embeddings.create.return_value = SimpleNamespace(
        data=[SimpleNamespace(embedding=[0.1] * EMBEDDING_DIMENSIONS)]
    )
    content = b"The same grant boilerplate, uploaded by two different organizations."
    file_hash = hashlib.sha256(content).hexdigest()

    responses = {}
    for t, name in ((tenant, "a-copy.txt"), (other_tenant, "b-copy.txt")):
        act_as(t.principal)
        responses[t.org_id] = (name, client.post(
            f"/orgs/{t.org_id}/documents/upload", files={"file": (name, content, "text/plain")}
        ))
    # Neither short-circuits on the other's completed copy (that would be a
    # 200 carrying the other org's filename and chunk_count).
    for name, resp in responses.values():
        assert resp.status_code == 202
        body = resp.json()
        assert (body["status"], body["original_filename"], body["chunk_count"]) == ("processing", name, None)

    with tenant._admin.cursor() as cur:
        cur.execute(
            "SELECT org_id::text, document_id, status FROM documents WHERE file_hash = %s AND org_id = ANY(%s::uuid[])",
            (file_hash, [tenant.org_id, other_tenant.org_id]),
        )
        docs = {org: (doc_id, status) for org, doc_id, status in cur.fetchall()}
        cur.execute(
            "SELECT org_id::text, document_id, chunk_id, source_url FROM chunks WHERE document_id = ANY(%s)",
            ([docs[o][0] for o in docs],),
        )
        chunks = cur.fetchall()
    tenant._admin.commit()

    assert set(docs) == {tenant.org_id, other_tenant.org_id}
    assert all(status == "completed" for _, status in docs.values())
    assert docs[tenant.org_id][0] != docs[other_tenant.org_id][0]
    per_org = {o: [c for c in chunks if c[0] == o] for o in docs}
    assert len(per_org[tenant.org_id]) == len(per_org[other_tenant.org_id]) > 0
    for org, rows in per_org.items():
        assert all(doc_id == docs[org][0] and url.startswith(f"upload://{org}/") for _, doc_id, _, url in rows)
    a_ids = {c[2] for c in per_org[tenant.org_id]}
    b_ids = {c[2] for c in per_org[other_tenant.org_id]}
    assert not a_ids & b_ids
    # No cross-org embedding reuse (§2): each org paid for its own chunks.
    assert mock_openai_client.embeddings.create.call_count == len(a_ids) + len(b_ids)


def test_dual_org_admin_upload_never_short_circuits_on_the_other_orgs_copy(
    client, tenant, other_tenant, act_as, mock_openai_client, monkeypatch
):
    # One person administers BOTH orgs, so RLS alone would show them org A's
    # completed row while they upload to org B. Only the upload pre-check's
    # own org_id filter keeps B's upload to B (answer #2): it must be a fresh
    # 202 for B, never a 200 replaying A's document.
    from tests.conftest import _runtime_connect

    other_tenant.grant(tenant.principal, "org_admin")
    monkeypatch.setattr("app.api.documents.get_connection", lambda: _runtime_connect(tenant._runtime_password))
    mock_openai_client.embeddings.create.return_value = SimpleNamespace(
        data=[SimpleNamespace(embedding=[0.1] * EMBEDDING_DIMENSIONS)]
    )
    content = b"Bytes one person uploads to both of the orgs they administer."
    file_hash = hashlib.sha256(content).hexdigest()
    act_as(tenant.principal)

    first = client.post(f"/orgs/{tenant.org_id}/documents/upload", files={"file": ("a-copy.txt", content, "text/plain")})
    assert first.status_code == 202
    # Control: a repeat in org A DOES short-circuit, so A's copy really is complete.
    again = client.post(f"/orgs/{tenant.org_id}/documents/upload", files={"file": ("a-copy.txt", content, "text/plain")})
    assert again.status_code == 200 and again.json()["status"] == "completed"

    second = client.post(
        f"/orgs/{other_tenant.org_id}/documents/upload", files={"file": ("b-copy.txt", content, "text/plain")}
    )
    assert second.status_code == 202
    body = second.json()
    assert (body["status"], body["original_filename"], body["chunk_count"]) == ("processing", "b-copy.txt", None)

    with tenant._admin.cursor() as cur:
        cur.execute(
            "SELECT org_id::text, status FROM documents WHERE file_hash = %s AND org_id = ANY(%s::uuid[])",
            (file_hash, [tenant.org_id, other_tenant.org_id]),
        )
        rows = dict(cur.fetchall())
    tenant._admin.commit()
    assert rows == {tenant.org_id: "completed", other_tenant.org_id: "completed"}


# --- Identities that must reach nothing ---------------------------------------

_REFUSED = [
    "point_person",
    "contributor",
    "budget_owner",
    "authorized_approver",
    "support_grant",
    "platform_admin",
    "other_org_admin",
]


def _identity(kind, tenant, request):
    """Builds the identity AND returns a check proving it is what it claims
    to be, so a refusal can't come from a setup that created nobody."""
    if kind == "support_grant":
        p = tenant.add_user(platform_admin=True)
        tenant.grant_support(p)
        return p, ("SELECT app_active_support_grant(%s, %s)", (tenant.org_id, p.user_id))
    if kind == "platform_admin":
        p = tenant.add_user(platform_admin=True)
        return p, (
            "SELECT u.is_platform_admin AND NOT app_is_member(%s, u.user_id, "
            "ARRAY['org_admin','point_person','contributor','budget_owner','authorized_approver']) "
            "AND NOT app_active_support_grant(%s, u.user_id) FROM users u WHERE u.user_id = %s",
            (tenant.org_id, tenant.org_id, p.user_id),
        )
    if kind == "other_org_admin":
        other = request.getfixturevalue("other_tenant")
        return other.principal, (
            "SELECT app_is_member(%s, %s, ARRAY['org_admin'])", (other.org_id, other.principal.user_id)
        )
    p = tenant.add_member(kind)
    return p, ("SELECT app_is_member(%s, %s, ARRAY[%s])", (tenant.org_id, p.user_id, kind))


def _vault_counts(conn, org_id) -> tuple[int, int]:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM documents WHERE org_id = %s", (org_id,))
        docs = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM chunks WHERE org_id = %s", (org_id,))
        chunks = cur.fetchone()[0]
    conn.rollback()
    return docs, chunks


def test_control_org_admin_sees_the_seeded_vault(tenant):
    # The refusal cases below assert (0, 0) against this same seed.
    _seed_chunk(tenant, f"leak-ctl-{tenant.org_id[:8]}", _vector(2), "seeded")
    assert _vault_counts(tenant.conn, tenant.org_id) == (1, 1)


@pytest.mark.parametrize("kind", _REFUSED)
def test_identity_without_org_admin_reaches_no_vault_content(
    kind, client, tenant, act_as, request, mock_openai_client, monkeypatch
):
    chunk_id = f"leak-{kind[:6]}-{tenant.org_id[:8]}"
    _seed_chunk(tenant, chunk_id, _vector(3), "Org content nobody but its org_admin may read.")
    # The (0, 0) below must mean "hidden", not "never seeded".
    assert _vault_counts(tenant.conn, tenant.org_id) == (1, 1)
    principal, (check_sql, check_args) = _identity(kind, tenant, request)
    with tenant._admin.cursor() as cur:
        cur.execute(check_sql, check_args)
        assert cur.fetchone()[0] is True, f"{kind}: setup didn't create the identity it claims"
    tenant._admin.rollback()

    # Layer 1, the route guard: a uniform 403 on every vault route.
    background = MagicMock()
    monkeypatch.setattr("app.api.documents._process_upload_background", background)
    act_as(principal)
    for method, path, kwargs in (
        ("POST", f"/orgs/{tenant.org_id}/query", {"json": {"question": "Anything?"}}),
        ("GET", f"/orgs/{tenant.org_id}/sources/{chunk_id}", {}),
        ("POST", f"/orgs/{tenant.org_id}/documents/upload", {"files": {"file": ("x.txt", b"x", "text/plain")}}),
    ):
        resp = client.request(method, path, **kwargs)
        assert resp.status_code == 403, (kind, path)
        assert resp.json()["detail"] == "You aren't allowed to do that.", (kind, path)
    background.assert_not_called()
    mock_openai_client.embeddings.create.assert_not_called()

    # Layer 2, RLS on its own: the same identity probing SQL directly as
    # app_runtime, with no route in front, reads nothing and writes nothing.
    conn = tenant.runtime_connection(principal)
    try:
        assert _vault_counts(conn, tenant.org_id) == (0, 0)
        assert fetch_candidates(conn, _vector(3), tenant.org_id, CANDIDATE_POOL_SIZE) == []
        # The WITH CHECK violation specifically — a revoked grant or a guard
        # trigger would also raise 42501 and must not count as proof of RLS.
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO documents (org_id, file_hash, original_filename, content_type, status, uploaded_at) "
                    "VALUES (%s, 'leak-probe', 'x.txt', 'text/plain', 'processing', now())",
                    (tenant.org_id,),
                )
        conn.rollback()
        # UPDATE/DELETE under RLS don't raise; they match zero rows.
        with conn.cursor() as cur:
            cur.execute("UPDATE chunks SET chunk_text = 'tampered' WHERE org_id = %s", (tenant.org_id,))
            assert cur.rowcount == 0
            cur.execute("UPDATE documents SET status = 'failed' WHERE org_id = %s", (tenant.org_id,))
            assert cur.rowcount == 0
            cur.execute("DELETE FROM chunks WHERE org_id = %s", (tenant.org_id,))
            assert cur.rowcount == 0
            cur.execute("DELETE FROM documents WHERE org_id = %s", (tenant.org_id,))
            assert cur.rowcount == 0
        conn.commit()
        assert _vault_counts(tenant.conn, tenant.org_id) == (1, 1)  # nothing changed underneath
    finally:
        conn.close()


# --- Guard against a future vault route that forgets the guard ----------------


def _calls(dependant) -> set:
    found = {dependant.call}
    for sub in dependant.dependencies:
        found |= _calls(sub)
    return found


def _api_routes(routes):
    """Every APIRoute and APIWebSocketRoute, including inside included
    routers. FastAPI 0.141 wraps each include_router() in an _IncludedRouter
    (routes under .original_router) instead of flattening them onto
    app.routes; older versions flatten. Paths are as declared: main.py
    includes every router with no prefix. A prefix added later would make a
    path here miss it, and the exact-set assertions below would then fail
    loudly, not pass silently."""
    from fastapi.routing import APIRoute, APIWebSocketRoute

    for r in routes:
        if isinstance(r, (APIRoute, APIWebSocketRoute)):
            yield r
        elif getattr(r, "original_router", None) is not None:
            yield from _api_routes(r.original_router.routes)


# Org-scoped routes that legitimately aren't vault routes: membership,
# support-grant and invitation administration (Phase B, own guards).
_NON_VAULT_ORG_MODULES = {"app.api.admin", "app.api.invitations"}


def test_every_vault_route_is_org_admin_guarded():
    from app.api.org_scope import require_org_admin

    routes = list(_api_routes(app.routes))
    assert any(r.path == "/health" for r in routes)  # the walk really reached the routers
    guarded = {r.path for r in routes if require_org_admin in _calls(r.dependant)}
    assert guarded == _VAULT_PATHS
    # Any org-scoped route outside the admin/invitation modules is a vault
    # route by default, whatever module it lives in — so a new
    # /orgs/{org_id}/export can't ship without the guard.
    org_scoped = {
        r.path for r in routes if r.path.startswith("/orgs/{org_id}/") and r.endpoint.__module__ not in _NON_VAULT_ORG_MODULES
    }
    assert org_scoped == _VAULT_PATHS


def test_admin_and_invitation_routes_cannot_reach_vault_code():
    # The two modules exempted above must not import their way into vault
    # reads (retrieval, the embedding pipeline, or the vault route modules).
    forbidden = ("app.rag", "app.embeddings", "app.chunking", "app.api.documents", "app.api.query", "app.api.sources")
    api_dir = Path(__file__).resolve().parents[2] / "app" / "api"
    for name in ("admin.py", "invitations.py"):
        tree = ast.parse((api_dir / name).read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
                imported |= {f"{node.module}.{a.name}" for a in node.names}
        assert not {m for m in imported if m.startswith(forbidden)}, name


# Matches table references in SQL: FROM/INTO/UPDATE/JOIN/TRUNCATE/COPY, with
# optional TABLE/ONLY, schema prefix and quotes. Docstrings are skipped, so
# prose can't satisfy or trip it.
_VAULT_SQL = re.compile(r'\b(from|into|update|join|truncate|copy)\s+(table\s+)?(only\s+)?"?(public\.)?"?(chunks|documents)\b')

# Where vault SQL may live, and why. Anything new must be added here on
# purpose, with its guard story.
_VAULT_SQL_ALLOWED = {
    "app/api/documents.py",  # upload ledger; route guarded by require_org_admin
    "app/api/query.py",  # citation lookup; route guarded
    "app/api/sources.py",  # point lookup; route guarded
    "app/rag/retrieval.py",  # called only from /query
    "app/embeddings/pipeline.py",  # called only from the upload background task
    "app/db/migrate.py",  # owner-run migration/report CLI, not reachable from any route
}


def _docstring_ids(tree) -> set:
    ids = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body:
            first = n.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                ids.add(id(first.value))
    return ids


def test_only_known_modules_touch_vault_tables():
    root = Path(__file__).resolve().parents[2]
    touching = set()
    for path in (root / "app").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        skip = _docstring_ids(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
                if _VAULT_SQL.search(" ".join(node.value.lower().split())):
                    touching.add(path.relative_to(root).as_posix())
    assert touching <= _VAULT_SQL_ALLOWED, touching - _VAULT_SQL_ALLOWED
    # And the sweep still finds the real SQL (docstrings excluded), so it
    # can't go blind without failing.
    assert touching == _VAULT_SQL_ALLOWED
