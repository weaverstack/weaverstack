"""Public ``weaver.execute(...)``: ad hoc T-SQL, Spark SQL, Python or DAX.

.. code-block:: text

    tsql       Warehouse/<Item>       every result set, in order
    spark-sql  Lakehouse/<Item>       the last statement's result
    python     Lakehouse/<Item>       printed output, run in Fabric
    dax        SemanticModel/<Item>   one query's rows

The item resolves to its configured target, or else to the Fabric item of the
same name; no catalogue is read. Each result is read to ``limit`` rows where it
runs. Execution records nothing, so no bookmark or load state moves.

:func:`execute_stream` yields T-SQL rows while they are read, so a large result
is never held whole; :func:`execute` collects the same stream.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..declaration.model import LAKEHOUSE, SEMANTIC_MODEL, WAREHOUSE, WeaverItemId
from ..errors import CommandError, ExecuteError, IdentityError, OutcomeUnknown
from ..representation import ReportAlias

TSQL = "tsql"
SPARK_SQL = "spark-sql"
PYTHON = "python"
DAX = "dax"

#: The item type each engine runs against.
ENGINES = {
    TSQL: WAREHOUSE,
    SPARK_SQL: LAKEHOUSE,
    PYTHON: LAKEHOUSE,
    DAX: SEMANTIC_MODEL,
}

DEFAULT_LIMIT = 100

#: Printed Python output returned, in characters.
OUTPUT_LIMIT = 100_000


@dataclass(frozen=True)
class ResultSet:
    """Rows read to the limit; ``truncated`` when the result had more."""

    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    truncated: bool = False

    def to_mapping(self) -> dict:
        return {
            "columns": list(self.columns),
            "rows": [list(row) for row in self.rows],
            "truncated": self.truncated,
        }


@dataclass(frozen=True)
class ExecuteResult(ReportAlias):
    """What ``source`` returned where it ran."""

    engine: str
    item: str
    target: str
    result_sets: tuple[ResultSet, ...] = ()
    #: Printed Python output.
    output: str | None = None
    output_truncated: bool = False
    seconds: float = 0.0
    limit: int = DEFAULT_LIMIT
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_mapping(self) -> dict:
        mapping: dict[str, Any] = {
            "status": "succeeded",
            "engine": self.engine,
            "item": self.item,
            "target": self.target,
            "limit": self.limit,
            # After the rows, so a streamed document can write it last.
            "result_sets": [each.to_mapping() for each in self.result_sets],
            "seconds": round(self.seconds, 3),
        }
        if self.output is not None:
            mapping["output"] = self.output
            mapping["output_truncated"] = self.output_truncated
        return mapping


class StreamedResultSet:
    """One result set whose rows arrive as they are read.

    Iterate it, or its :meth:`batches`, once. ``truncated`` and ``count`` are
    final when the rows are exhausted.
    """

    def __init__(self, columns: tuple[str, ...], events: Iterator[Any]) -> None:
        self.columns = columns
        self.truncated = False
        self.count = 0
        self._events = events
        self._done = False

    def batches(self) -> Iterator[tuple[tuple[Any, ...], ...]]:
        from ..sql.execution import ResultEnd

        while not self._done:
            # None once a stream that failed has nothing left to read.
            event = next(self._events, None)
            if event is None or isinstance(event, ResultEnd):
                self.truncated = event is not None and event.truncated
                self._done = True
                return
            self.count += len(event.rows)
            yield event.rows

    def __iter__(self) -> Iterator[tuple[Any, ...]]:
        for batch in self.batches():
            yield from batch

    def collect(self) -> ResultSet:
        rows = tuple(self)
        return ResultSet(columns=self.columns, rows=rows, truncated=self.truncated)


@dataclass
class ExecuteStream:
    """What ``source`` returns where it runs, its result sets read as they come.

    ``result_sets`` yields each set once, in order; a set left unread is read
    to its end before the next. ``seconds`` is final once they are exhausted.
    ``events`` is the engine's :mod:`weaver.sql.execution` result events.
    """

    engine: str
    item: str
    target: str
    events: Iterator[Any] = field(default_factory=lambda: iter(()), repr=False)
    output: str | None = None
    output_truncated: bool = False
    limit: int = DEFAULT_LIMIT
    started: float = field(default_factory=time.monotonic)
    finished: float | None = None

    def __post_init__(self) -> None:
        self.result_sets: Iterator[StreamedResultSet] = self._read()

    def _read(self) -> Iterator[StreamedResultSet]:
        for start in self.events:
            each = StreamedResultSet(start.columns, self.events)
            yield each
            for _batch in each.batches():
                pass
        self.finished = time.monotonic()

    @property
    def seconds(self) -> float:
        finished = self.finished if self.finished is not None else time.monotonic()
        return finished - self.started

    def collect(self) -> ExecuteResult:
        """Read every result set and return them held as one result."""

        sets = tuple(each.collect() for each in self.result_sets)
        return ExecuteResult(
            engine=self.engine,
            item=self.item,
            target=self.target,
            result_sets=sets,
            output=self.output,
            output_truncated=self.output_truncated,
            seconds=self.seconds,
            limit=self.limit,
        )


def execute(
    engine: str,
    item: str,
    command: str | None = None,
    *,
    file: str | Path | None = None,
    workspace: str | None = None,
    environment: str | None = None,
    workspace_config: str | Path | None = None,
    limit: int = DEFAULT_LIMIT,
    session=None,
) -> ExecuteResult:
    """Run ``command``, or the contents of ``file``, against one item.

    ``engine`` is ``tsql``, ``spark-sql``, ``python`` or ``dax``, and ``item``
    is the Weaver item it runs against, such as ``Warehouse/Curated``.

    T-SQL runs as one batch and returns every result set. Spark SQL runs its
    statements in order, with the Lakehouse attached, and returns the last
    one's result. Python runs in Fabric as ``__main__``, with ``spark``
    attached to the Lakehouse, and returns what it printed. DAX runs one query.

    A failure raises :class:`~weaver.errors.ExecuteError` with what the engine
    reported. When a request may have reached Fabric and its response was
    lost, :class:`~weaver.errors.OutcomeUnknown` says so; nothing is sent again.
    """

    with execute_stream(
        engine,
        item,
        command,
        file=file,
        workspace=workspace,
        environment=environment,
        workspace_config=workspace_config,
        limit=limit,
        session=session,
    ) as streamed:
        return streamed.collect()


@contextmanager
def execute_stream(
    engine: str,
    item: str,
    command: str | None = None,
    *,
    file: str | Path | None = None,
    workspace: str | None = None,
    environment: str | None = None,
    workspace_config: str | Path | None = None,
    limit: int = DEFAULT_LIMIT,
    session=None,
) -> Iterator[ExecuteStream]:
    """As :func:`execute`, yielding an :class:`ExecuteStream` to read in the block.

    T-SQL rows are fetched in bounded batches while the stream is read, and
    the Session and its connection stay open until the block ends. The batch
    has run and its first rows are read before the stream is yielded, so a
    statement that fails at once raises here. A failure while later rows are
    read raises from the stream.
    """

    from .items import uncatalogued_target
    from .workspace import operation_workspace

    kind = ENGINES.get(engine)
    if kind is None:
        raise CommandError(
            f"engine must be one of {', '.join(ENGINES)}, got {engine!r}"
        )
    target_item = _item(item, kind=kind, engine=engine)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise CommandError("limit must be a positive integer")
    text = _source(command, file)
    # Tracebacks name the file; a desktop path means nothing in Fabric.
    origin = {"origin": Path(file).name if file is not None else "<command>"}

    resolved = operation_workspace(
        "execute",
        workspace=workspace,
        environment=environment,
        workspace_config=workspace_config,
        session=session,
        needs_catalogue=False,
    )
    physical = uncatalogued_target(resolved, target_item).name

    from ..sessions.host import use_or_create_session

    with use_or_create_session(session, workspace=resolved) as opened:
        with opened.task("Execute", f"{engine} {target_item}"):
            started = time.monotonic()
            try:
                found = _RUN[engine](
                    opened,
                    text,
                    workspace=resolved,
                    physical=physical,
                    limit=limit,
                    **(origin if engine == "python" else {}),
                )
            except OutcomeUnknown as exc:
                raise _uncertain(exc, engine, target_item) from exc
            events = _reported(found.pop("events", ()), engine, target_item)
            try:
                streamed = ExecuteStream(
                    engine=engine,
                    item=str(target_item),
                    target=physical,
                    events=_primed(events),
                    limit=limit,
                    started=started,
                    **found,
                )
                yield streamed
                # Read what the caller left, so the batch commits.
                for _each in streamed.result_sets:
                    pass
            finally:
                events.close()


def _uncertain(exc: OutcomeUnknown, engine: str, target_item) -> OutcomeUnknown:
    return OutcomeUnknown(
        f"{engine} on {target_item} did not report back, so it may have run: {exc}"
    )


def _reported(events, engine: str, target_item) -> Iterator[Any]:
    """``events``, with a lost response said to be uncertain and not retried."""

    try:
        yield from events
    except OutcomeUnknown as exc:
        raise _uncertain(exc, engine, target_item) from exc


def _primed(events: Iterator[Any]) -> Iterator[Any]:
    """``events``, read up to the first rows or the end before it is returned."""

    from ..sql.execution import ResultColumns

    read = []
    for event in events:
        read.append(event)
        if not isinstance(event, ResultColumns):
            break

    def resumed():
        yield from read
        yield from events

    return resumed()


def _events(result_sets) -> Iterator[Any]:
    """Result sets already held, as the events a T-SQL stream yields."""

    from ..sql.execution import ResultColumns, ResultEnd, ResultRows

    for each in result_sets:
        yield ResultColumns(each.columns)
        if each.rows:
            yield ResultRows(each.rows)
        yield ResultEnd(truncated=each.truncated)


def _item(text: str, *, kind: str, engine: str) -> WeaverItemId:
    try:
        parsed = WeaverItemId.parse(text)
    except (IdentityError, TypeError, ValueError):
        parsed = None
    if parsed is None or parsed.item_type != kind:
        raise CommandError(f"{engine} runs against a {kind}/Name item, got {text!r}")
    return parsed


def _source(command: str | None, file) -> str:
    if (command is None) == (file is None):
        raise CommandError("Give exactly one of command and file.")
    if file is None:
        text = command
    else:
        path = Path(file).expanduser()
        try:
            text = path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            raise CommandError(f"File not found: {path}") from None
        except UnicodeDecodeError as exc:
            raise CommandError(f"{path} is not UTF-8 text: {exc}") from None
    if not text.strip():
        raise CommandError("There is nothing to execute.")
    return text


# --- engines -------------------------------------------------------------------


def _tsql(session, text: str, *, workspace, physical: str, limit: int) -> dict:
    from ..targets import ItemRef, WarehouseTarget

    events = session.stream_tsql_limited(
        text,
        target=WarehouseTarget(ItemRef(physical)),
        limit=limit,
        workspace=workspace,
    )
    return {"events": _failing_as_execute(events, physical)}


def _failing_as_execute(events, physical: str) -> Iterator[Any]:
    from ..sql.errors import SqlExecutionError

    try:
        yield from events
    except OutcomeUnknown:
        raise
    except SqlExecutionError as exc:
        raise ExecuteError(f"T-SQL failed on {physical}: {exc}") from exc


#: Fabric runs this with ``spark`` and ``emit`` defined, after ``_statements``
#: and ``_limit``; it imports no Weaver.
_SPARK_SQL_PROGRAM = """\
import traceback as _traceback
_columns, _rows, _failure = [], [], None
try:
    for _statement in _statements[:-1]:
        spark.sql(_statement)
    _frame = spark.sql(_statements[-1])
    _columns = list(_frame.columns)
    if _columns:
        _rows = [list(_row) for _row in _frame.limit(_limit + 1).collect()]
except Exception:
    _failure = _traceback.format_exc()
emit({
    "columns": _columns,
    "rows": _rows[:_limit],
    "truncated": len(_rows) > _limit,
    "error": _failure,
})
"""


def _spark_sql_program(statements, limit: int) -> str:
    return (
        f"_statements = {list(statements)!r}\n_limit = {limit!r}\n" + _SPARK_SQL_PROGRAM
    )


def _spark_sql(session, text: str, *, workspace, physical: str, limit: int) -> dict:
    from ..sql_statements import split_statements

    statements = [each for each in split_statements(text) if each.strip()]
    if not statements:
        raise CommandError("There is nothing to execute.")
    found = session.execute_source(
        _spark_sql_program(statements, limit),
        lakehouse=physical,
        name="execute.spark_sql",
        workspace=workspace,
    )
    if found.get("error"):
        raise ExecuteError(f"Spark SQL failed on {physical}:\n{found['error']}")
    return {
        "events": _events(
            (
                ResultSet(
                    columns=tuple(found["columns"]),
                    rows=tuple(tuple(row) for row in found["rows"]),
                    truncated=bool(found["truncated"]),
                ),
            )
        )
    }


#: As the Spark SQL program, after ``_source``, ``_origin`` and ``_limit``.
#: The source runs as ``__main__`` and keeps at most ``_limit`` printed
#: characters however much it prints.
_PYTHON_PROGRAM = """\
import contextlib as _contextlib
import io as _io
import traceback as _traceback


class _Bounded(_io.TextIOBase):
    def __init__(self, limit):
        self.kept = []
        self.room = limit
        self.truncated = False

    def writable(self):
        return True

    def write(self, text):
        if len(text) > self.room:
            self.truncated = True
        if self.room > 0:
            piece = text[: self.room]
            self.kept.append(piece)
            self.room -= len(piece)
        return len(text)


_buffer = _Bounded(_limit)
_failure = None
try:
    with _contextlib.redirect_stdout(_buffer):
        exec(
            compile(_source, _origin, "exec"),
            {"__name__": "__main__", "spark": spark},
        )
except SystemExit as _exit:
    if _exit.code not in (None, 0):
        _failure = _traceback.format_exc()
except BaseException:
    _failure = _traceback.format_exc()
emit({
    "output": "".join(_buffer.kept),
    "truncated": _buffer.truncated,
    "error": _failure,
})
"""


def _python_program(source: str, limit: int, origin: str = "<command>") -> str:
    return (
        f"_source = {source!r}\n_origin = {origin!r}\n_limit = {limit!r}\n"
        + _PYTHON_PROGRAM
    )


def _python(
    session,
    text: str,
    *,
    workspace,
    physical: str,
    limit: int,
    origin: str = "<command>",
) -> dict:
    found = session.execute_source(
        _python_program(text, OUTPUT_LIMIT, origin),
        lakehouse=physical,
        name="execute.python",
        workspace=workspace,
    )
    if found.get("error"):
        printed = found.get("output") or ""
        before = f"Printed before it failed:\n{printed}\n" if printed else ""
        raise ExecuteError(f"Python failed in Fabric:\n{before}{found['error']}")
    return {
        "output": found.get("output") or "",
        "output_truncated": bool(found.get("truncated")),
    }


def _dax(session, text: str, *, workspace, physical: str, limit: int) -> dict:
    from ..fabric.client import FabricError
    from ..targets import ItemRef

    model = session.semantic_model(ItemRef(physical), workspace=workspace)
    try:
        rows = model.query_dax(text)
    except OutcomeUnknown:
        raise
    except FabricError as exc:
        raise ExecuteError(f"DAX failed on {physical}: {exc}") from exc
    # Power BI returns the whole response; the limit applies to what is kept.
    columns = tuple(rows[0]) if rows else ()
    return {
        "events": _events(
            (
                ResultSet(
                    columns=columns,
                    rows=tuple(
                        tuple(row.get(column) for column in columns)
                        for row in rows[:limit]
                    ),
                    truncated=len(rows) > limit,
                ),
            )
        )
    }


_RUN = {TSQL: _tsql, SPARK_SQL: _spark_sql, PYTHON: _python, DAX: _dax}


__all__ = [
    "DEFAULT_LIMIT",
    "ENGINES",
    "ExecuteResult",
    "ExecuteStream",
    "ResultSet",
    "StreamedResultSet",
    "execute",
    "execute_stream",
]
