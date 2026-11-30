"""Every API route except /health needs a signed-in user (DECISIONS #169),
and every document-vault route additionally needs that user to be
`org_admin` of the org in the path (DECISIONS #181) — checked with real
signed tokens and real `users`/`org_memberships` rows, not the sign-in
stand-in the other tests in this directory use (tests/api/conftest.py).

These exercise app.api.org_scope.require_org_admin (the route layer).
RLS, the second layer, is proven separately by tests/db/test_vault_rls.py
and by the app_runtime-backed route tests (tests/api/conftest.py); here
get_auth_context's connection is the local compose login, which bypasses
RLS, so a 403 below can only have come from the route guard itself."""

from __future__ import annotations

import hashlib
import uuid
from uuid import uuid4
from unittest.mock import MagicMock

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.auth.context import AuthContext, get_auth_context
from app.rag.generation import UngroundedAnswerError

# Imported so pytest finds the token and user fixtures in this module (they
# live in tests/auth/conftest.py, which this directory can't see).
from tests.auth.conftest import cognito_env, make_token, other_key, signing_key, user_row  # noqa: F401

# Any org id works for the sign-in checks: they run before the org check.
_SOME_ORG = uuid4()


def _vault_routes(org_id):
    return [
        ("POST", f"/orgs/{org_id}/query", {"json": {"question": "What are the eligibility rules?"}}),
        ("GET", f"/orgs/{org_id}/sources/does-not-exist", {}),
        ("POST", f"/orgs/{org_id}/documents/upload", {"files": {"file": ("x.txt", b"content", "text/plain")}}),
    ]


PROTECTED = _vault_routes(_SOME_ORG)


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("method,path,kwargs", PROTECTED)
def test_no_token_is_401(client, cognito_env, method, path, kwargs):  # noqa: F811
    resp = client.request(method, path, **kwargs)
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Sign-in required."


@pytest.mark.parametrize("method,path,kwargs", PROTECTED)
def test_retired_upload_key_opens_nothing(client, cognito_env, monkeypatch, method, path, kwargs):  # noqa: F811
    # Even with the old env var set to the very value sent, the header is ignored.
    monkeypatch.setenv("UPLOAD_API_KEY", "retired-key")
    resp = client.request(method, path, headers={"X-Upload-Api-Key": "retired-key"}, **kwargs)
    assert resp.status_code == 401


@pytest.mark.parametrize("method,path,kwargs", PROTECTED)
def test_forged_token_is_401(client, cognito_env, make_token, other_key, method, path, kwargs):  # noqa: F811
    resp = client.request(method, path, headers=_bearer(make_token(key=other_key)), **kwargs)
    assert resp.status_code == 401


@pytest.mark.parametrize("method,path,kwargs", PROTECTED)
def test_valid_token_without_account_is_403(client, cognito_env, make_token, method, path, kwargs):  # noqa: F811
    token = make_token(sub="sub-nobody-" + uuid.uuid4().hex[:10])
    resp = client.request(method, path, headers=_bearer(token), **kwargs)
    assert resp.status_code == 403


def test_unconfigured_sign_in_is_503_on_every_protected_route(client, monkeypatch):
    for name in ("COGNITO_REGION", "COGNITO_USER_POOL_ID", "COGNITO_APP_CLIENT_ID"):
        monkeypatch.delenv(name, raising=False)
    for method, path, kwargs in PROTECTED:
        resp = client.request(method, path, headers=_bearer("not-a-real-token"), **kwargs)
        assert resp.status_code == 503, path


def test_anonymous_callers_with_bad_bodies_still_get_401_not_validation_errors(client, cognito_env):  # noqa: F811
    # A well-formed JSON body missing its field, and an upload with no file
    # part: the sign-in check runs before body validation, so neither
    # reveals anything about the request shape to an anonymous caller.
    assert client.post(f"/orgs/{_SOME_ORG}/query", json={}).status_code == 401
    assert client.post(f"/orgs/{_SOME_ORG}/documents/upload").status_code == 401


def test_signed_in_user_with_no_membership_is_403_on_every_vault_route(
    client, cognito_env, make_token, user_row, tenant  # noqa: F811
):
    sub = "sub-test-" + uuid.uuid4().hex[:12]
    user_row(sub)
    for method, path, kwargs in _vault_routes(tenant.org_id):
        resp = client.request(method, path, headers=_bearer(make_token(sub=sub)), **kwargs)
        assert resp.status_code == 403, path
        assert resp.json()["detail"] == "You aren't allowed to do that.", path


@pytest.mark.parametrize("role", ["point_person", "contributor", "budget_owner", "authorized_approver"])
def test_active_non_admin_member_is_403_on_every_vault_route(
    client, cognito_env, make_token, tenant, monkeypatch, role  # noqa: F811
):
    # Amber's answer #3 (DECISIONS #181): a legitimate, active member of the
    # org who isn't org_admin gets no vault access in this pass.
    monkeypatch.setattr("app.api.documents._process_upload_background", MagicMock())
    member = tenant.add_member(role)
    for method, path, kwargs in _vault_routes(tenant.org_id):
        resp = client.request(method, path, headers=_bearer(make_token(sub=member.cognito_sub)), **kwargs)
        assert resp.status_code == 403, (role, path)


def test_org_admin_of_another_org_is_403(client, cognito_env, make_token, tenant, other_tenant):  # noqa: F811
    # Answer #2: locked to exactly the org in the path — administering a
    # different org opens nothing here.
    token = make_token(sub=other_tenant.principal.cognito_sub)
    for method, path, kwargs in _vault_routes(tenant.org_id):
        assert client.request(method, path, headers=_bearer(token), **kwargs).status_code == 403, path


def test_unknown_org_is_the_same_403_as_a_forbidden_one(client, cognito_env, make_token, tenant):  # noqa: F811
    # Anti-enumeration: a real org_admin probing an org id that doesn't
    # exist can't tell it apart from one that exists but isn't theirs.
    token = make_token(sub=tenant.principal.cognito_sub)
    for method, path, kwargs in _vault_routes(uuid4()):
        resp = client.request(method, path, headers=_bearer(token), **kwargs)
        assert resp.status_code == 403, path
        assert resp.json()["detail"] == "You aren't allowed to do that.", path


def test_org_admin_reaches_sources(client, cognito_env, make_token, tenant):  # noqa: F811
    resp = client.get(
        f"/orgs/{tenant.org_id}/sources/does-not-exist",
        headers=_bearer(make_token(sub=tenant.principal.cognito_sub)),
    )
    assert resp.status_code == 404  # past sign-in and the org check; the chunk just isn't there


def test_org_admin_reaches_query(client, cognito_env, make_token, tenant, monkeypatch):  # noqa: F811
    def ungrounded(*args, **kwargs):
        raise UngroundedAnswerError("no valid citations survived after retry")

    monkeypatch.setattr("app.api.query.answer_query", ungrounded)
    resp = client.post(
        f"/orgs/{tenant.org_id}/query",
        json={"question": "What is the CBA?"},
        headers=_bearer(make_token(sub=tenant.principal.cognito_sub)),
    )
    assert resp.status_code == 200
    assert resp.json()["not_in_corpus"] is True


def test_org_admin_can_upload(client, cognito_env, make_token, tenant, monkeypatch):  # noqa: F811
    monkeypatch.setattr("app.api.documents._process_upload_background", MagicMock())
    content = ("auth-required upload " + uuid.uuid4().hex).encode()
    file_hash = hashlib.sha256(content).hexdigest()
    resp = client.post(
        f"/orgs/{tenant.org_id}/documents/upload",
        files={"file": ("auth.txt", content, "text/plain")},
        headers=_bearer(make_token(sub=tenant.principal.cognito_sub)),
    )
    assert resp.status_code == 202
    assert resp.json()["file_hash"] == file_hash
    # The ledger row lands in this tenant's org; its teardown removes it.


def test_acting_user_survives_a_route_rollback(cognito_env, make_token, user_row):  # noqa: F811
    # The upload route rolls back on some error paths; the identity the
    # database reads (app.user_id) must still be set afterwards (#166).
    sub = "sub-test-" + uuid.uuid4().hex[:12]
    user_row(sub)
    probe = FastAPI()

    @probe.get("/probe")
    def probe_route(ctx: AuthContext = Depends(get_auth_context)):
        ctx.conn.rollback()
        with ctx.conn.cursor() as cur:
            cur.execute("SELECT current_setting('app.user_id', true)")
            return {"acting": cur.fetchone()[0], "user_id": str(ctx.principal.user_id)}

    body = TestClient(probe).get("/probe", headers=_bearer(make_token(sub=sub))).json()
    assert body["acting"] == body["user_id"]


def test_health_and_static_page_stay_open(client):
    assert client.get("/health").status_code == 200
    assert client.get("/").status_code == 200
