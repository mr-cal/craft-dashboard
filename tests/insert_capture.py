"""Capture the real SQL statements a mock session was asked to execute.

Collector unit tests stage writes on ``AsyncMock``/``MagicMock`` sessions, so
the production code builds real statements that nothing executes. Asserting on
those statements (rather than on a patched dialect function returning MagicMocks)
keeps the statement-construction path under test: a broken upsert fails the test
instead of silently recording MagicMock attributes.
"""

from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.dml import Insert


def inserted_statements(session_mock) -> list[Insert]:
    """Return the INSERT statements executed on *session_mock*, in order."""
    return [
        call.args[0]
        for call in session_mock.execute.call_args_list
        if isinstance(call.args[0], Insert)
    ]


def inserted_values(session_mock, index: int = 0) -> dict:
    """Return the bound values of the *index*th INSERT staged on the session.

    Keys are the statements' column names (so the Issue ``metadata_`` attribute
    appears as ``metadata``); columns not set explicitly appear as ``None``.
    """
    stmt = inserted_statements(session_mock)[index]
    return stmt.compile(dialect=postgresql.dialect()).params
