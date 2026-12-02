"""What an exception may put in the shared log group (DECISIONS #193).

Every org logs to one group. A database error's text carries a DETAIL line
with key values or, for a NOT NULL/CHECK violation, the whole failing row,
which for `chunks` includes document text. So a server-reported database
error is logged by type and primary message only, never DETAIL. The primary
message can still carry a bad input value (e.g. `invalid input syntax for
type uuid: "..."`). A client-side error (refused connection, closed
connection, timeout) has no server diagnostics and never a DETAIL, so it
keeps its full message: that's what tells a refused connection from bad
auth."""

from __future__ import annotations

import psycopg


def exc_summary(exc: BaseException) -> str:
    if isinstance(exc, psycopg.Error) and exc.diag.sqlstate is not None:
        return f"{type(exc).__name__}: {exc.diag.message_primary or '(no message)'}"
    return f"{type(exc).__name__}: {exc}"
