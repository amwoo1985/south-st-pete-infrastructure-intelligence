"""Fixtures for tests exercising app/api/ over FastAPI's TestClient.

Every test in this directory requires the docker-compose `db` service to
be up, same as tests/db/ (tests/db/conftest.py's docstring) — app.api.main
imports app.db.connection directly and its lifespan checks the real
schema is current on startup (tests/conftest.py migrates it first), and the vault routes (`/orgs/{org_id}/sources`,
`/orgs/{org_id}/documents/upload`) do real reads/writes against the real
`chunks`/`documents` tables rather than a mocked DB, consistent with this repo's "no precedent
for mocking Postgres" convention (tests/db/conftest.py).

OpenAI is still always mocked (DECISIONS #72/#90) — no test in this
directory makes a real OpenAI network call; `client` fixture below patches
app.api.dependencies._openai_client with a MagicMock, and
tests/api/test_query.py additionally patches app.api.query.answer_query
directly so the real RAG pipeline's OpenAI calls never fire either.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.auth.context import AuthContext, get_auth_context


@pytest.fixture(scope="session")
def client():
    # TestClient as a context manager triggers app.api.main's lifespan
    # (startup: assert_schema_current against the real local DB; shutdown: nothing, no teardown needed) exactly like a
    # real `uvicorn` run would.
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def mock_openai_client(monkeypatch):
    """Replaces app.api.dependencies' module-level OpenAI client singleton
    with a MagicMock for the duration of one test — belt-and-suspenders
    alongside directly mocking answer_query()/chunk-processing in
    individual test modules, so no code path in these tests can
    accidentally make a real network call to OpenAI even if a future
    change stops mocking answer_query directly."""
    mock_client = MagicMock()
    monkeypatch.setattr("app.api.dependencies._openai_client", mock_client)
    return mock_client


@pytest.fixture(autouse=True)
def _signed_in(request):
    """Every protected route needs a signed-in user (DECISIONS #169), and
    the vault routes need that user to be `org_admin` of the org in the
    path (DECISIONS #181). These tests are about what the routes do, so they
    replace the sign-in check with the `tenant` fixture's real org_admin
    (tests/conftest.py) on a real, identified connection — a real
    membership, so require_org_admin and RLS both run for real. Tests reach
    the same org via their own `tenant` argument. tests/api/test_auth_required.py
    (opted out here) exercises the real sign-in check with real tokens."""
    if request.module.__name__.rsplit(".", 1)[-1] in ("test_auth_required", "test_admin", "test_invitations"):
        yield
        return

    tenant = request.getfixturevalue("tenant")

    def fake_context():
        # A real app_runtime login (what the deployed API uses), not
        # get_connection() — locally that's the compose superuser, which
        # bypasses RLS and would make these tests prove nothing about it.
        conn = tenant.runtime_connection()
        try:
            yield AuthContext(principal=tenant.principal, conn=conn)
        finally:
            conn.close()

    app.dependency_overrides[get_auth_context] = fake_context
    yield
    app.dependency_overrides.pop(get_auth_context, None)
