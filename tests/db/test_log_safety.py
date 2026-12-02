"""exc_summary (DECISIONS #193): a database error is logged by type and
primary message, never its DETAIL line (key values, or a whole row)."""

import psycopg
import pytest

from app.log_safety import exc_summary


def test_database_error_summary_leaves_out_detail(tenant):
    conn = tenant.conn
    with conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE log_safety_t (k text PRIMARY KEY)")
        cur.execute("INSERT INTO log_safety_t VALUES ('ROW-SECRET')")
        with pytest.raises(psycopg.errors.UniqueViolation) as info:
            cur.execute("INSERT INTO log_safety_t VALUES ('ROW-SECRET')")
    conn.rollback()
    assert "ROW-SECRET" in str(info.value)  # the raw text does carry it
    summary = exc_summary(info.value)
    assert "ROW-SECRET" not in summary
    assert summary.startswith("UniqueViolation: duplicate key value")


def test_client_side_database_errors_keep_their_message(tenant):
    # A refused/closed connection has no server diagnostics and no DETAIL;
    # its message is the only clue to what went wrong.
    conn = tenant.runtime_connection()
    conn.close()
    with pytest.raises(psycopg.OperationalError) as info:
        conn.execute("SELECT 1")
    assert exc_summary(info.value) == f"OperationalError: {info.value}"
    assert "closed" in exc_summary(info.value)


def test_other_errors_keep_their_message():
    assert exc_summary(ValueError("bad xref")) == "ValueError: bad xref"
