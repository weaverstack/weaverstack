"""Shared SQL statement, script, query, and transaction handling."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol

from .errors import SqlError, SqlExecutionError, SqlOutcomeUnknown
from .pool import SqlConnectionPool

SqlRow = dict[str, Any]


@dataclass(frozen=True)
class ProcedureResult:
    """A procedure's result sets and output parameters."""

    outputs: "SqlRow"
    result_sets: tuple[tuple["SqlRow", ...], ...]


@dataclass(frozen=True)
class ResultColumns:
    """A result set begins; its rows follow in :class:`ResultRows` batches."""

    columns: tuple[str, ...]


@dataclass(frozen=True)
class ResultRows:
    """The next rows of the current result set, in order."""

    rows: tuple[tuple[Any, ...], ...]


@dataclass(frozen=True)
class ResultEnd:
    """The current result set ends; ``truncated`` when it had rows past the limit."""

    truncated: bool = False


ResultEvent = ResultColumns | ResultRows | ResultEnd

#: Bytes one fetch may ask the driver to bind. ``mssql-python`` allocates a
#: buffer of every column's declared width for each row a ``fetchmany`` asks
#: for before it returns any, so a batch is sized by the result's widths.
FETCH_BYTES = 64 * 1024 * 1024
#: Rows one fetch asks for, however narrow the result.
FETCH_ROWS = 1_000
#: Declared widths above this are fetched a row at a time by the driver.
_BOUND_WIDTH = 8_000


class SqlExecutor(Protocol):
    """The SQL surface used by Weaver operations."""

    def execute(
        self, statement: str, parameters: Sequence[object] | None = None
    ) -> None: ...

    def execute_script(self, script: str) -> None: ...

    def execute_each(self, groups: Sequence[Sequence[str]]) -> list[str | None]: ...

    def query(
        self, statement: str, parameters: Sequence[object] | None = None
    ) -> Sequence[SqlRow]: ...

    def query_result_sets(
        self, statement: str, parameters: Sequence[object] | None = None
    ) -> tuple[tuple[SqlRow, ...], ...]: ...

    def stream_limited(
        self, statement: str, *, limit: int
    ) -> Iterator[ResultEvent]: ...

    def call_procedure(
        self,
        procedure: str,
        *,
        inputs: Sequence[tuple[str, object]] = (),
        outputs: Sequence[tuple[str, str]] = (),
    ) -> SqlRow: ...

    def call_procedure_with_results(
        self,
        procedure: str,
        *,
        inputs: Sequence[tuple[str, object]] = (),
        outputs: Sequence[tuple[str, str]] = (),
    ) -> ProcedureResult: ...


class PooledSqlExecutor:
    """Execute through one owned or injected bounded connection pool."""

    def __init__(self, pool: SqlConnectionPool, *, owns_pool: bool = False) -> None:
        self.pool = pool
        self.owns_pool = owns_pool

    def execute(
        self, statement: str, parameters: Sequence[object] | None = None
    ) -> None:
        self._run(statement, parameters=parameters, query=False, drain=True)

    def execute_script(self, script: str) -> None:
        self._run(script, parameters=None, query=False, drain=True)

    def execute_each(self, groups: Sequence[Sequence[str]]) -> list[str | None]:
        """Run independent statement groups in one round trip; each group's error."""

        from .round_trip import read_outcomes, round_trip_script

        # The outcome is the batch's last result set, after every group's own.
        rows = self._run(
            round_trip_script(groups),
            parameters=None,
            query=True,
            drain=False,
            last_result_set=True,
        )
        outcomes = read_outcomes(str(rows[0]["outcome"] or ""), len(groups))
        return [outcomes[position] for position in range(len(groups))]

    def query(
        self, statement: str, parameters: Sequence[object] | None = None
    ) -> Sequence[SqlRow]:
        return self._run(statement, parameters=parameters, query=True, drain=False)

    def query_result_sets(
        self, statement: str, parameters: Sequence[object] | None = None
    ) -> tuple[tuple[SqlRow, ...], ...]:
        """Return every result set in order; :meth:`query` returns only the first."""

        sets = self._run(
            statement,
            parameters=parameters,
            query=True,
            drain=False,
            all_result_sets=True,
        )
        return tuple(tuple(rows) for rows in sets)

    def stream_limited(self, statement: str, *, limit: int) -> Iterator[ResultEvent]:
        """Run ``statement`` once and yield every result set as it is read.

        Each set is read in batches of bounded size to at most ``limit`` rows,
        plus one row to learn whether it had more. Rows past that are never
        fetched. The connection is held until the stream ends, and the batch
        commits only when it is read to the end; a stream closed early rolls
        back and discards the connection.
        """

        with self._cursor("query") as (connection, cursor):
            cursor.execute(statement)
            yield from _limited_events(cursor, limit)
            connection.commit()

    def call_procedure(
        self,
        procedure: str,
        *,
        inputs: Sequence[tuple[str, object]] = (),
        outputs: Sequence[tuple[str, str]] = (),
    ) -> SqlRow:
        """Return a procedure's outputs from Weaver's final result set.

        ``mssql-python`` cannot bind output parameters, so Weaver declares and
        projects them in T-SQL. Earlier result sets are ignored.
        """

        if not outputs:
            raise SqlExecutionError(
                f"{procedure} was called for its outputs and none were named"
            )
        row = self._run(
            _output_parameter_batch(procedure, inputs, outputs),
            parameters=[value for _name, value in inputs],
            query=True,
            drain=False,
            last_result_set=True,
        )
        if not row:
            raise SqlExecutionError(
                f"{procedure} returned no output row. Rebuild its item to restore "
                "the Weaver procedure"
            )
        return row[0]

    def call_procedure_with_results(
        self,
        procedure: str,
        *,
        inputs: Sequence[tuple[str, object]] = (),
        outputs: Sequence[tuple[str, str]] = (),
    ) -> "ProcedureResult":
        """Return a procedure's result sets and final output projection together.

        Keeping both from one execution ensures Test rows and counts describe
        the same data.
        """

        if not outputs:
            raise SqlExecutionError(
                f"{procedure} was called for its outputs and none were named"
            )
        sets = self._run(
            _output_parameter_batch(procedure, inputs, outputs),
            parameters=[value for _name, value in inputs],
            query=True,
            drain=False,
            all_result_sets=True,
        )
        if not sets or not sets[-1]:
            raise SqlExecutionError(
                f"{procedure} returned no output row. Rebuild its item to restore "
                "the Weaver procedure"
            )
        return ProcedureResult(
            outputs=sets[-1][0],
            result_sets=tuple(tuple(rows) for rows in sets[:-1]),
        )

    def _run(
        self,
        statement: str,
        *,
        parameters: Sequence[object] | None,
        query: bool,
        drain: bool,
        last_result_set: bool = False,
        all_result_sets: bool = False,
    ):
        with self._cursor("query" if query else "SQL execution") as (
            connection,
            cursor,
        ):
            if parameters is None:
                cursor.execute(statement)
            else:
                cursor.execute(statement, tuple(parameters))

            if query:
                if all_result_sets:
                    rows = _every_result_set(cursor)
                elif last_result_set:
                    rows = _final_rows(cursor)
                else:
                    rows = _rows(cursor)
                connection.commit()
                return rows

            if drain:
                _drain(cursor)
            connection.commit()
            return None

    @contextmanager
    def _cursor(self, operation: str):
        """A leased connection and a new cursor on it.

        A failure, or a caller that stops early, rolls back and discards the
        connection, so an unread result or open transaction is never reused.
        The cursor closes before the rollback: a connection still holding an
        unread result refuses the rollback as busy.
        """

        with self.pool.lease() as lease:
            connection = lease.connection
            cursor = None

            def close_cursor() -> None:
                nonlocal cursor
                if cursor is None:
                    return
                closing, cursor = cursor, None
                try:
                    closing.close()
                except Exception:
                    lease.discard()

            def abandon() -> None:
                lease.discard()
                close_cursor()
                _rollback(connection)

            try:
                cursor = connection.cursor()
                yield connection, cursor
            except SqlError:
                abandon()
                raise
            except Exception as exc:
                abandon()
                error = SqlOutcomeUnknown if _response_lost(exc) else SqlExecutionError
                raise error(
                    f"{operation} failed on {self.pool.endpoint}: {exc}"
                ) from exc
            except BaseException:
                abandon()
                raise
            finally:
                close_cursor()

    def close(self) -> None:
        if self.owns_pool:
            self.pool.close()

    def __enter__(self) -> "PooledSqlExecutor":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False


#: SQLSTATEs reported after a statement may have been sent. A server's own
#: refusal, a serialization failure included, is a known failure.
_LOST_RESPONSE = ("08S01", "08003", "08007", "01002", "40003", "HYT00", "HYT01")


def _response_lost(exc: BaseException) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    # The driver keeps no SQLSTATE on its exceptions. Each is built from one
    # entry of its SQLSTATE table, so its class and ``driver_error`` name it.
    driver_error = getattr(exc, "driver_error", None)
    if not isinstance(driver_error, str):
        return False
    try:
        from mssql_python.exceptions import sqlstate_to_exception
    except ImportError:
        return False
    for sqlstate in _LOST_RESPONSE:
        known = sqlstate_to_exception(sqlstate, "")
        if type(known) is type(exc) and known.driver_error == driver_error:
            return True
    return False


def _output_parameter_batch(
    procedure: str,
    inputs: Sequence[tuple[str, object]],
    outputs: Sequence[tuple[str, str]],
) -> str:
    """Build a parameterised batch whose final row contains procedure outputs.

    Output locals are prefixed to avoid parameter-name collisions.
    """

    declares = "\n".join(
        f"declare @weaver_out_{name} {type_name};" for name, type_name in outputs
    )
    arguments = [f"@{name} = ?" for name, _value in inputs] + [
        f"@{name} = @weaver_out_{name} output" for name, _type in outputs
    ]
    projection = ", ".join(f"@weaver_out_{name} as {name}" for name, _type in outputs)
    call = f"exec {procedure}\n    " + "\n  , ".join(arguments) + ";"
    return f"{declares}\n\n{call}\n\nselect {projection};"


def _rows(cursor) -> list[SqlRow]:
    if cursor.description is None:
        return []
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _final_rows(cursor) -> list[SqlRow]:
    """Consume preceding result sets and return only the last."""

    latest: list[SqlRow] = []
    while True:
        if cursor.description is not None:
            latest = _rows(cursor)
        if not cursor.nextset():
            return latest


def _every_result_set(cursor) -> list[list[SqlRow]]:
    """Every result set the batch produced, in order.

    Statements without columns do not produce result sets.
    """

    sets: list[list[SqlRow]] = []
    while True:
        if cursor.description is not None:
            sets.append(_rows(cursor))
        if not cursor.nextset():
            return sets


def _limited_events(cursor, limit: int) -> Iterator[ResultEvent]:
    """Every result set, each fetched in bounded batches to ``limit`` + 1 rows."""

    while True:
        description = cursor.description
        if description is not None:
            yield ResultColumns(tuple(column[0] for column in description))
            batch = fetch_rows(description)
            read = 0
            while read <= limit:
                rows = cursor.fetchmany(min(batch, limit + 1 - read))
                if not rows:
                    break
                kept = rows[: limit - read]
                read += len(rows)
                if kept:
                    yield ResultRows(tuple(tuple(row) for row in kept))
            yield ResultEnd(truncated=read > limit)
        if not cursor.nextset():
            return


def fetch_rows(description) -> int:
    """Rows one fetch may ask for, so the driver binds at most :data:`FETCH_BYTES`.

    A column's declared width is ``description`` item 3. An unknown or
    unbounded width is a value the driver fetches a row at a time.
    """

    row_bytes = 0
    for column in description:
        width = column[3] if len(column) > 3 else None
        if not isinstance(width, int) or not 0 < width <= _BOUND_WIDTH:
            width = 0
        # Up to four bytes a character, a terminator and a length indicator.
        row_bytes += 4 * (width + 1) + 8
    return max(1, min(FETCH_ROWS, FETCH_BYTES // max(row_bytes, 1)))


def _drain(cursor) -> None:
    """Consume all result sets so multi-statement T-SQL can commit reliably."""

    while True:
        if cursor.description is not None:
            cursor.fetchall()
        if not cursor.nextset():
            return


def _rollback(connection) -> None:
    try:
        connection.rollback()
    except Exception:
        pass
