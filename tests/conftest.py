"""Shared pytest configuration. Per-area fixtures live in each test
subpackage's own conftest.py (tests/api, tests/db, tests/rag).

Every test that touches Postgres runs against a schema brought current by
the real migration runner (app/db/migrate.py) once per session — the same
path a deploy uses, not a test-only shortcut.
"""

from __future__ import annotations

import os
import secrets
from contextlib import contextmanager
from dataclasses import dataclass, field

import psycopg
import pytest

from app.auth.principal import Principal


@pytest.fixture(scope="session", autouse=True)
def _migrated_schema():
    from app.db.connection import get_migration_connection
    from app.db.migrate import up

    try:
        conn = get_migration_connection()
    except psycopg.OperationalError:
        # DB not running (pure unit-test run): DB-backed tests fail on their
        # own connection attempts. A missing .env value is NOT caught here;
        # it fails loud at session start.
        yield
        return
    try:
        up(conn)
    finally:
        conn.close()
    yield


def as_system_job(conn, reason: str = "test setup"):
    """Marks a privileged (non-app_runtime) connection as running a named
    system job, the only way the audit triggers accept a change with no
    acting user (DECISIONS #166). Mirrors what the admin CLI does."""
    with conn.cursor() as cur:
        cur.execute("SELECT set_config('app.system_job', %s, false)", (reason,))
    conn.commit()
    return conn


# --- Document-vault tenant (Phase C, DECISIONS #181) ------------------------


@dataclass
class Tenant:
    """One real organization with one real `org_admin` and one real
    `documents` row (chunks.document_id's required FK target). `conn` is a
    real `app_runtime` login (not get_connection(), which locally logs in as
    the compose superuser and bypasses RLS) already identified as that
    org_admin, so it is subject to migration 0008's RLS exactly like a
    deployed request is. `runtime_connection()` opens another one the same
    way (tests/api/conftest.py uses it for each request)."""

    conn: psycopg.Connection
    org_id: str
    document_id: str
    principal: Principal
    _admin: psycopg.Connection
    _runtime_password: str
    _extra_users: list = field(default_factory=list)

    def runtime_connection(self, principal: Principal | None = None) -> psycopg.Connection:
        """A fresh app_runtime connection, identified as `principal` (this
        tenant's org_admin by default)."""
        conn = _runtime_connect(self._runtime_password)
        with conn.cursor() as cur:
            cur.execute("SELECT set_config('app.user_id', %s, false)", (str((principal or self.principal).user_id),))
        conn.commit()
        return conn

    def grant(self, principal: Principal, role: str) -> None:
        """Gives an EXISTING person (e.g. another tenant's org_admin) `role`
        in this org, granted by this tenant's org_admin -- for people who
        legitimately belong to two orgs. Removed at teardown."""
        with self._admin.cursor() as cur:
            cur.execute("SELECT set_config('app.user_id', %s, false)", (str(self.principal.user_id),))
            cur.execute(
                "INSERT INTO org_memberships (org_id, user_id, role) VALUES (%s, %s, %s)",
                (self.org_id, principal.user_id, role),
            )
            cur.execute("SELECT set_config('app.user_id', '', false)")
        self._admin.commit()

    def add_user(self, *, platform_admin: bool = False) -> Principal:
        """A real, enabled user with NO membership in any org (e.g. a
        platform admin). Removed at teardown."""
        tag = secrets.token_hex(6)
        sub, email = f"sub-vault-user-{tag}", f"vault-user-{tag}@example.org"
        with self._admin.cursor() as cur:
            cur.execute("SELECT set_config('app.user_id', %s, false)", (str(self.principal.user_id),))
            cur.execute(
                "INSERT INTO users (cognito_sub, email, is_platform_admin) VALUES (%s, %s, %s) RETURNING user_id",
                (sub, email, platform_admin),
            )
            user_id = cur.fetchone()[0]
            cur.execute("SELECT set_config('app.user_id', '', false)")
        self._admin.commit()
        self._extra_users.append(user_id)
        return Principal(
            user_id=user_id, cognito_sub=sub, email=email, display_name=None, is_platform_admin=platform_admin
        )

    def grant_support(self, support: Principal) -> None:
        """An active consented support-access grant on this org, created by
        this org's own org_admin acting for real (the grant trigger has no
        privileged path for INSERT)."""
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO support_access_grants (org_id, support_user_id, reason, expires_at) "
                "VALUES (%s, %s, 'leak test', now() + interval '3 days')",
                (self.org_id, support.user_id),
            )
        self.conn.commit()

    def add_member(self, role: str) -> Principal:
        """Adds another real, active member of this org in `role` (granted
        by this tenant's org_admin), for tests that need a legitimate
        non-org_admin member. Removed with the tenant at teardown."""
        tag = secrets.token_hex(6)
        with self._admin.cursor() as cur:
            cur.execute("SELECT set_config('app.user_id', %s, false)", (str(self.principal.user_id),))
            cur.execute(
                "INSERT INTO users (cognito_sub, email) VALUES (%s, %s) RETURNING user_id",
                (f"sub-vault-{role}-{tag}", f"vault-{role}-{tag}@example.org"),
            )
            user_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO org_memberships (org_id, user_id, role) VALUES (%s, %s, %s)",
                (self.org_id, user_id, role),
            )
            cur.execute("SELECT set_config('app.user_id', '', false)")
        self._admin.commit()
        self._extra_users.append(user_id)
        return _principal(user_id, f"sub-vault-{role}-{tag}", f"vault-{role}-{tag}@example.org")


_RUNTIME_PASSWORD = secrets.token_urlsafe(24)


def _runtime_connect(password: str) -> psycopg.Connection:
    from pgvector.psycopg import register_vector

    from app.db import migrate

    conn = psycopg.connect(
        host=os.environ.get("LOCAL_DB_HOST", "127.0.0.1"),
        port=os.environ.get("LOCAL_DB_PORT", "5432"),
        user=migrate.RUNTIME_ROLE,
        password=password,
        dbname=os.environ["LOCAL_DB_NAME"],
    )
    register_vector(conn)
    return conn


def _principal(user_id, sub: str, email: str) -> Principal:
    return Principal(user_id=user_id, cognito_sub=sub, email=email, display_name=None, is_platform_admin=False)


@contextmanager
def make_tenant(label: str = "vault"):
    """Bootstraps a Tenant through the privileged role (org_memberships
    forbids a self-grant even there, so a distinct second person grants the
    org_admin role), then removes everything it created -- including after a
    setup step fails partway, so a broken setup can't leak rows into the
    shared dev DB.

    Known, pre-existing side effect (not new here; tests/db/test_vault_rls.py
    does the same): ensure_runtime_role rotates the dev DB's real
    app_runtime password, so a locally running API using the .env password
    stops authenticating until it's re-migrated."""
    from app.db import migrate
    from app.db.connection import get_migration_connection

    tag = secrets.token_hex(8)
    # One app_runtime password for the session, re-asserted by every tenant:
    # tests/db/test_vault_rls.py resets it per module, and two tenants in one
    # test must not clobber each other's.
    runtime_password = _RUNTIME_PASSWORD
    admin = get_migration_connection()
    created_users: list = []
    created_org = None
    conn = None
    tenant = None
    try:
        migrate.ensure_runtime_role(admin, runtime_password)
        as_system_job(admin, f"{label} tenant setup")
        sub, email = f"sub-{label}-{tag}", f"{label}-{tag}@example.org"
        with admin.cursor() as cur:
            cur.execute("INSERT INTO users (cognito_sub, email) VALUES (%s, %s) RETURNING user_id", (sub, email))
            user_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO users (cognito_sub, email) VALUES (%s, %s) RETURNING user_id",
                (f"sub-{label}-granter-{tag}", f"{label}-granter-{tag}@example.org"),
            )
            granter_id = cur.fetchone()[0]
            cur.execute("SELECT set_config('app.user_id', %s, false)", (str(user_id),))
            cur.execute(
                "INSERT INTO organizations (legal_name) VALUES (%s) RETURNING org_id", (f"Test Org {label} {tag}",)
            )
            org_id = cur.fetchone()[0]
            cur.execute("SELECT set_config('app.user_id', %s, false)", (str(granter_id),))
            cur.execute(
                "INSERT INTO org_memberships (org_id, user_id, role) VALUES (%s, %s, 'org_admin')", (org_id, user_id)
            )
            cur.execute("SELECT set_config('app.user_id', %s, false)", (str(user_id),))
            cur.execute(
                "INSERT INTO documents (org_id, file_hash, original_filename, content_type, status, uploaded_at) "
                "VALUES (%s, %s, 'fixture.txt', 'text/plain', 'processing', now()) RETURNING document_id",
                (org_id, f"hash-{label}-{tag}"),
            )
            document_id = cur.fetchone()[0]
            cur.execute("SELECT set_config('app.user_id', '', false)")
        admin.commit()
        created_users, created_org = [user_id, granter_id], org_id

        conn = _runtime_connect(runtime_password)
        with conn.cursor() as cur:
            cur.execute("SELECT set_config('app.user_id', %s, false)", (str(user_id),))
        conn.commit()

        tenant = Tenant(
            conn=conn,
            org_id=str(org_id),
            document_id=str(document_id),
            principal=_principal(user_id, sub, email),
            _admin=admin,
            _runtime_password=runtime_password,
        )
        yield tenant
    finally:
        if conn is not None:
            conn.rollback()
            conn.close()
        admin.rollback()
        users = created_users + (tenant._extra_users if tenant else [])
        if created_org is not None:
            with admin.cursor() as cur:
                cur.execute("DELETE FROM chunks WHERE org_id = %s", (created_org,))
                cur.execute("DELETE FROM documents WHERE org_id = %s", (created_org,))
                cur.execute(
                    "DELETE FROM support_access_grants WHERE org_id = %s OR support_user_id = ANY(%s) "
                    "OR consented_by = ANY(%s) OR revoked_by = ANY(%s)",
                    (created_org, users, users, users),
                )
                # A user here may also hold a membership in another test org
                # (Tenant.grant), which would otherwise block deleting them.
                cur.execute(
                    "DELETE FROM org_memberships WHERE org_id = %s OR user_id = ANY(%s)", (created_org, users)
                )
                cur.execute(
                    "DELETE FROM audit_log WHERE org_id = %s OR actor_user_id = ANY(%s)", (created_org, users)
                )
                cur.execute("DELETE FROM organizations WHERE org_id = %s", (created_org,))
                cur.execute("DELETE FROM users WHERE user_id = ANY(%s)", (users,))
            admin.commit()
        admin.close()


@pytest.fixture
def tenant():
    with make_tenant("tenant") as t:
        yield t


@pytest.fixture
def other_tenant():
    """A second, unrelated org — for cross-org isolation checks."""
    with make_tenant("other") as t:
        yield t
