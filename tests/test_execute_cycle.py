"""`weaver execute`: ad hoc T-SQL, Spark SQL, Python and DAX against one item."""

from __future__ import annotations

import json
import sys
import types
from contextlib import contextmanager
from datetime import date

import pytest
from support.weaver_test import weaver_test

import weaver
from weaver.declaration.model import WeaverItemId
from weaver.errors import CommandError, ExecuteError, OutcomeUnknown
from weaver.operations.execute import (
    ResultSet,
    _python_program,
    _spark_sql_program,
)
from weaver.sessions.testing import TestSession
from weaver.sql.errors import SqlExecutionError
from weaver.workspaces import TargetDeclaration, Workspace

WORKSPACE = Workspace(
    workspace="Sales Analytics",
    targets={
        WeaverItemId.parse("Warehouse/Curated"): TargetDeclaration("Curated_Dev"),
        WeaverItemId.parse("Lakehouse/Landing"): TargetDeclaration("Landing_Dev"),
        WeaverItemId.parse("SemanticModel/Reporting"): TargetDeclaration(
            "Reporting_Dev"
        ),
    },
)


@pytest.fixture
def session():
    return TestSession(workspace=WORKSPACE)


def _calls(session, kind):
    return [call for call in session.calls if call.kind == kind]


# --- T-SQL ---------------------------------------------------------------------


@weaver_test()
def test_tsql_runs_against_the_configured_warehouse(session):
    session.answer_tsql("select 1 as Value", [{"Value": 1}])

    result = weaver.execute(
        "tsql", "Warehouse/Curated", "select 1 as Value", session=session
    )

    (call,) = _calls(session, "tsql")
    assert call.body == ["select 1 as Value"]
    assert call.detail["target"].warehouse.name == "Curated_Dev"
    assert result.target == "Curated_Dev"
    assert result.result_sets == (ResultSet(columns=("Value",), rows=((1,),)),)


@weaver_test()
def test_an_unconfigured_item_runs_against_the_item_of_its_name(session):
    weaver.execute("tsql", "Warehouse/Reference", "select 1", session=session)

    (call,) = _calls(session, "tsql")
    assert call.detail["target"].warehouse.name == "Reference"


@weaver_test()
def test_tsql_reads_to_the_limit(session):
    session.answer_tsql("select n", [{"n": n} for n in range(5)])

    result = weaver.execute(
        "tsql", "Warehouse/Curated", "select n", limit=3, session=session
    )

    (rows,) = result.result_sets
    assert rows.rows == ((0,), (1,), (2,))
    assert rows.truncated
    assert _calls(session, "tsql")[0].detail["limit"] == 3


@weaver_test()
def test_a_tsql_failure_says_what_the_warehouse_reported(session, monkeypatch):
    from weaver.sql.errors import SqlExecutionError

    def failing(*args, **kwargs):
        raise SqlExecutionError("Invalid object name 'dbo.Missing'.")
        yield

    monkeypatch.setattr(session, "stream_tsql_limited", failing)

    with pytest.raises(ExecuteError, match="Invalid object name 'dbo.Missing'"):
        weaver.execute(
            "tsql", "Warehouse/Curated", "select * from dbo.Missing", session=session
        )


@weaver_test()
def test_a_lost_response_is_uncertain_and_not_retried(session, monkeypatch):
    from weaver.sql.errors import SqlOutcomeUnknown

    attempts = []

    def lost(*args, **kwargs):
        attempts.append(args)
        raise SqlOutcomeUnknown("connection reset")
        yield

    monkeypatch.setattr(session, "stream_tsql_limited", lost)

    with pytest.raises(OutcomeUnknown, match="may have run"):
        weaver.execute(
            "tsql", "Warehouse/Curated", "delete from dbo.Order", session=session
        )
    assert len(attempts) == 1


# --- the limited T-SQL read ------------------------------------------------------


class _Cursor:
    """Result sets as a driver presents them; each fetch takes the next rows.

    ``width`` is each column's declared size, description item 3.
    """

    def __init__(self, sets, *, width=10):
        self._sets = [(columns, iter(rows)) for columns, rows in sets]
        self.width = width
        self.fetched = []
        self.executed = []
        self.closed = False

    def execute(self, statement, parameters=None):
        self.executed.append(statement)

    @property
    def description(self):
        columns, _rows = self._sets[0]
        if columns is None:
            return None
        return [(name, str, None, self.width, self.width, 0, True) for name in columns]

    def fetchmany(self, size):
        _columns, rows = self._sets[0]
        self.fetched.append(size)
        return [row for _, row in zip(range(size), rows)]

    def fetchall(self):  # pragma: no cover - the limited read must not use it
        raise AssertionError("fetchall reads every row")

    def nextset(self):
        self._sets.pop(0)
        return bool(self._sets)

    def close(self):
        self.closed = True


class _Connection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return self._cursor

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class _Pool:
    endpoint = "Curated_Dev"

    def __init__(self, cursor):
        self.connection = _Connection(cursor)
        self.discarded = False

    @contextmanager
    def lease(self):
        pool = self

        class Lease:
            connection = pool.connection

            def discard(self):
                pool.discarded = True

        yield Lease()


def _sets(events):
    """Stream events folded back into (columns, rows, truncated) per set."""

    from weaver.sql.execution import ResultColumns, ResultEnd, ResultRows

    folded = []
    for event in events:
        if isinstance(event, ResultColumns):
            folded.append([event.columns, [], None])
        elif isinstance(event, ResultRows):
            folded[-1][1].extend(event.rows)
        else:
            assert isinstance(event, ResultEnd)
            folded[-1][2] = event.truncated
    return [tuple(each) for each in folded]


@weaver_test()
def test_each_result_set_is_fetched_to_one_past_the_limit():
    from weaver.sql.execution import _limited_events

    cursor = _Cursor(
        [
            (("a",), [(1,), (2,), (3,), (4,)]),
            (None, []),
            (("b", "c"), [(4, 5)]),
        ]
    )

    sets = _sets(_limited_events(cursor, 2))

    assert sets == [
        (("a",), [(1,), (2,)], True),
        (("b", "c"), [(4, 5)], False),
    ]
    # The first set stops at the row that shows it had more; the second asks
    # again to learn it has ended.
    assert cursor.fetched == [3, 3, 2]


@weaver_test()
def test_a_limit_stops_fetching_however_many_rows_the_result_has():
    from weaver.sql.execution import FETCH_ROWS, PooledSqlExecutor

    cursor = _Cursor([(("n",), ((n,) for n in range(10_000_000)))])
    pool = _Pool(cursor)

    sets = _sets(PooledSqlExecutor(pool).stream_limited("select n", limit=2_500))

    ((columns, rows, truncated),) = sets
    assert rows == [(n,) for n in range(2_500)]
    assert truncated
    assert sum(cursor.fetched) == 2_501
    assert max(cursor.fetched) == FETCH_ROWS
    assert pool.connection.commits == 1


@pytest.mark.parametrize("width", [1, 50, 4_000, 8_000])
@weaver_test()
def test_a_fetch_asks_for_no_more_rows_than_the_driver_can_bind_in_its_budget(width):
    """The driver binds each column's declared width for every row asked for."""

    from weaver.sql.execution import FETCH_BYTES, fetch_rows

    description = [(f"c{n}", str, None, width, width, 0, True) for n in range(40)]

    rows = fetch_rows(description)

    assert rows >= 1
    assert rows * 40 * 2 * (width + 1) <= FETCH_BYTES


@weaver_test()
def test_an_unbounded_column_does_not_shrink_a_fetch():
    """``nvarchar(max)`` is read a row at a time by the driver, whatever is asked."""

    from weaver.sql.execution import FETCH_ROWS, fetch_rows

    assert fetch_rows([("Notes", str, None, 0, 0, 0, True)]) == FETCH_ROWS
    assert fetch_rows([("Notes", str, None, 1_073_741_823, 0, 0, True)]) == FETCH_ROWS
    assert fetch_rows([("Notes",)]) == FETCH_ROWS


@weaver_test()
def test_a_stream_closed_early_rolls_back_and_discards_its_connection():
    from weaver.sql.execution import PooledSqlExecutor

    cursor = _Cursor([(("n",), [(n,) for n in range(10)])])
    pool = _Pool(cursor)
    events = PooledSqlExecutor(pool).stream_limited("select n", limit=100)

    next(events)
    events.close()

    assert pool.connection.commits == 0
    assert pool.connection.rollbacks == 1
    assert pool.discarded
    assert cursor.closed


class _BusyConnection(_Connection):
    """Refuses a rollback while its cursor still holds an unread result."""

    def __init__(self, cursor, order):
        super().__init__(cursor)
        self.order = order

    def rollback(self):
        if not self._cursor.closed:
            raise RuntimeError("Connection is busy with results for another command")
        self.order.append("rollback")
        super().rollback()


@pytest.mark.parametrize("ending", ["closed early", "failed fetch"])
@weaver_test()
def test_an_abandoned_stream_closes_its_cursor_before_rolling_back(ending):
    from weaver.sql.execution import PooledSqlExecutor

    order = []

    def rows():
        yield (1,)
        raise ValueError("Conversion failed")

    class Cursor(_Cursor):
        def close(self):
            order.append("cursor close")
            super().close()

    cursor = Cursor([(("n",), rows())])
    pool = _Pool(cursor)
    pool.connection = _BusyConnection(cursor, order)
    events = PooledSqlExecutor(pool).stream_limited("select n", limit=100)

    if ending == "closed early":
        next(events)
        events.close()
    else:
        with pytest.raises(SqlExecutionError):
            list(events)

    assert order == ["cursor close", "rollback"]
    assert pool.connection.rollbacks == 1
    assert pool.discarded


@weaver_test()
def test_a_stream_that_finished_at_the_clocks_zero_keeps_its_time():
    from weaver.operations.execute import ExecuteStream

    stream = ExecuteStream("tsql", "Warehouse/Curated", "Curated_Dev", started=0.0)
    stream.finished = 0.0

    assert stream.seconds == 0.0


@weaver_test()
def test_a_failed_fetch_is_a_sql_failure_and_discards_its_connection():
    from weaver.sql.execution import PooledSqlExecutor

    def rows():
        yield (1,)
        raise ValueError("Conversion failed when converting the varchar value")

    cursor = _Cursor([(("n",), rows())])
    pool = _Pool(cursor)

    with pytest.raises(SqlExecutionError, match="Curated_Dev: Conversion failed"):
        list(PooledSqlExecutor(pool).stream_limited("select n", limit=100))
    assert pool.connection.rollbacks == 1
    assert pool.discarded


# --- streaming a large result ---------------------------------------------------

WIDE_ROWS = 100_000
WIDE_TEXT = 8
WIDE_NUMBERS = 8


def _wide_cursor():
    columns = tuple(f"Text{n}" for n in range(WIDE_TEXT)) + tuple(
        f"Number{n}" for n in range(WIDE_NUMBERS)
    )
    rows = (
        tuple(f"row {row} text {n} of the wide result" for n in range(WIDE_TEXT))
        + tuple(row * WIDE_NUMBERS + n for n in range(WIDE_NUMBERS))
        for row in range(WIDE_ROWS)
    )
    return _Cursor([(columns, rows)], width=8_000)


def _streaming_session(cursor):
    """A TestSession whose limited T-SQL read is the real pooled executor."""

    from weaver.sessions.base import Session
    from weaver.sql.execution import PooledSqlExecutor

    session = TestSession(workspace=WORKSPACE)
    pool = _Pool(cursor)
    executor = PooledSqlExecutor(pool)
    session.sql_executor = lambda target, workspace=None: executor
    session.stream_tsql_limited = Session.stream_tsql_limited.__get__(session)
    return session, pool


class _Sink:
    """Standard output that keeps only its size and when it was first written."""

    def __init__(self, cursor):
        self.cursor = cursor
        self.size = 0
        self.fetches_before_first_write = None

    def write(self, text):
        if self.fetches_before_first_write is None:
            self.fetches_before_first_write = len(self.cursor.fetched)
        self.size += len(text)
        return len(text)

    def flush(self):
        pass


@weaver_test()
def test_a_wide_result_of_a_hundred_thousand_rows_streams_to_json_in_bounded_memory(
    monkeypatch,
):
    """The result is about 60 MB of JSON; the process holds one batch of it."""

    import importlib
    import tracemalloc

    from weaver.sql.execution import FETCH_BYTES

    cli = importlib.import_module("weaver_cli.main")
    cursor = _wide_cursor()
    session, pool = _streaming_session(cursor)
    monkeypatch.setattr(cli, "_session", lambda args: session)
    sink = _Sink(cursor)
    monkeypatch.setattr(sys, "stdout", sink)

    tracemalloc.start()
    try:
        status = _main(
            "tsql",
            "Warehouse/Curated",
            "--command",
            "select * from dbo.Wide",
            "--limit",
            "500000",
            "--json",
        )
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert status == 0
    assert sink.size > 50_000_000
    assert peak < 20_000_000, f"peak {peak / 1e6:.1f} MB while streaming"
    assert sink.fetches_before_first_write <= 1
    assert max(cursor.fetched) * (WIDE_TEXT * 8_001 * 2) <= FETCH_BYTES
    assert pool.connection.commits == 1


def _stream(result_sets, **fields):
    from weaver.operations.execute import ExecuteStream, _events

    return ExecuteStream(events=_events(result_sets), **fields)


@pytest.mark.parametrize(
    "result_sets, output",
    [
        ((), None),
        ((), "printed\nlines"),
        ((ResultSet(columns=("n",), rows=()),), None),
        (
            (
                ResultSet(
                    columns=("n", "name", "tags", "when"),
                    rows=(
                        (1, 'Ünïcode "quoted"\nline', ["a", {"b": None}], None),
                        (2.5, "", [], date(2026, 11, 18)),
                    ),
                    truncated=True,
                ),
                ResultSet(columns=("only",), rows=((b"\x01",), ())),
            ),
            None,
        ),
    ],
    ids=["nothing", "printed", "no-rows", "several-sets"],
)
@weaver_test()
def test_streamed_json_is_the_document_the_whole_result_renders(result_sets, output):
    import io

    from weaver_cli.main import _ExecuteJson, _json_document

    fields = dict(
        engine="tsql",
        item="Warehouse/Curated",
        target="Curated_Dev",
        limit=5,
        output=output,
    )
    whole = _stream(result_sets, **fields).collect().to_mapping()
    streamed = _stream(result_sets, **fields)
    out = io.StringIO()

    _ExecuteJson(out).write(streamed)

    whole["seconds"] = round(streamed.seconds, 3)
    assert out.getvalue() == _json_document(whole) + "\n"


@weaver_test()
def test_a_failure_after_json_began_ends_the_output_and_exits_one(monkeypatch, capsys):
    import importlib

    from weaver.sql.errors import SqlExecutionError

    cli = importlib.import_module("weaver_cli.main")
    session = TestSession(workspace=WORKSPACE)

    def failing_later(*args, **kwargs):
        from weaver.sql.execution import ResultColumns, ResultRows

        yield ResultColumns(("n",))
        yield ResultRows(((1,),))
        raise SqlExecutionError("Arithmetic overflow error")

    monkeypatch.setattr(session, "stream_tsql_limited", failing_later)
    monkeypatch.setattr(cli, "_session", lambda args: session)

    status = _main("tsql", "Warehouse/Curated", "--command", "select n", "--json")

    captured = capsys.readouterr()
    assert status == 1
    assert captured.out.startswith('{\n  "status": "succeeded"')
    assert captured.out.endswith("\n")
    assert "T-SQL failed on Curated_Dev: Arithmetic overflow error" in captured.err


@weaver_test()
def test_a_failure_on_the_first_rows_is_a_json_failure(monkeypatch, capsys):
    import importlib

    from weaver.sql.errors import SqlExecutionError

    cli = importlib.import_module("weaver_cli.main")
    session = TestSession(workspace=WORKSPACE)

    def failing_at_once(*args, **kwargs):
        from weaver.sql.execution import ResultColumns

        yield ResultColumns(("n",))
        raise SqlExecutionError("Invalid column name 'm'")

    monkeypatch.setattr(session, "stream_tsql_limited", failing_at_once)
    monkeypatch.setattr(cli, "_session", lambda args: session)

    status = _main("tsql", "Warehouse/Curated", "--command", "select m", "--json")

    assert status == 1
    assert json.loads(capsys.readouterr().out) == {
        "status": "failed",
        "error": {
            "executor": "TDS",
            "message": "T-SQL failed on Curated_Dev: Invalid column name 'm'",
        },
    }


@weaver_test()
def test_a_set_the_caller_leaves_unread_is_read_so_the_batch_commits():
    from weaver.operations.execute import execute_stream

    cursor = _Cursor([(("a",), [(1,), (2,)]), (("b",), [(3,)])])
    session, pool = _streaming_session(cursor)

    with execute_stream(
        "tsql", "Warehouse/Curated", "select a; select b", session=session
    ) as streamed:
        first = next(streamed.result_sets)
        assert first.columns == ("a",)

    assert pool.connection.commits == 1
    assert not pool.discarded


# --- Spark SQL -----------------------------------------------------------------


class _Frame:
    def __init__(self, columns, rows):
        self.columns = columns
        self._rows = rows
        self.limited = None

    def limit(self, size):
        self.limited = size
        return _Frame(self.columns, self._rows[:size])

    def collect(self):
        return self._rows


class _Spark:
    def __init__(self, frames=None, failing=None):
        self.statements = []
        self.frames = frames or {}
        self.failing = failing

    def sql(self, statement):
        self.statements.append(statement)
        if statement == self.failing:
            raise RuntimeError(f"cannot run {statement}")
        return self.frames.get(statement, _Frame([], []))


def _run(program: str, spark) -> dict:
    emitted = []
    exec(program, {"spark": spark, "emit": emitted.append})
    (value,) = emitted
    return json.loads(json.dumps(value, default=str))


@weaver_test()
def test_the_spark_program_runs_every_statement_and_limits_the_last_in_fabric():
    frame = _Frame(["n"], [(0,), (1,), (2,), (3,)])
    spark = _Spark(frames={"select n from Sales.Order": frame})

    found = _run(
        _spark_sql_program(["set x = 1", "select n from Sales.Order"], 2),
        spark,
    )

    assert spark.statements == ["set x = 1", "select n from Sales.Order"]
    assert found == {
        "columns": ["n"],
        "rows": [[0], [1]],
        "truncated": True,
        "error": None,
    }


@weaver_test()
def test_the_spark_program_reports_a_failure_instead_of_raising():
    found = _run(
        _spark_sql_program(["select boom"], 5),
        _Spark(failing="select boom"),
    )

    assert "cannot run select boom" in found["error"]


@weaver_test()
def test_spark_sql_runs_with_the_lakehouse_attached(session):
    session.answer_python(
        {"columns": ["n"], "rows": [[1]], "truncated": False, "error": None}
    )

    result = weaver.execute(
        "spark-sql",
        "Lakehouse/Landing",
        "set x = 1; select n from Sales.Order",
        session=session,
    )

    (call,) = _calls(session, "python")
    assert call.detail == {"lakehouse": "Landing_Dev", "name": "execute.spark_sql"}
    assert "'select n from Sales.Order'" in call.body
    assert result.result_sets == (ResultSet(columns=("n",), rows=((1,),)),)


@weaver_test()
def test_a_spark_sql_failure_carries_the_trace(session):
    session.answer_python(
        {"columns": [], "rows": [], "truncated": False, "error": "AnalysisException"}
    )

    with pytest.raises(ExecuteError, match="AnalysisException"):
        weaver.execute("spark-sql", "Lakehouse/Landing", "select 1", session=session)


# --- Python --------------------------------------------------------------------


@weaver_test()
def test_the_python_program_returns_what_it_printed():
    found = _run(
        _python_program("print(spark.sql('select 1').columns)", 1000),
        _Spark(frames={"select 1": _Frame(["one"], [])}),
    )

    assert found == {"output": "['one']\n", "truncated": False, "error": None}


@weaver_test()
def test_the_python_program_keeps_output_printed_before_a_failure():
    found = _run(
        _python_program("print('started')\n1 / 0", 1000),
        _Spark(),
    )

    assert found["output"] == "started\n"
    assert "ZeroDivisionError" in found["error"]


@weaver_test()
def test_the_python_program_truncates_long_output():
    found = _run(_python_program("print('x' * 50)", 10), _Spark())

    assert found["output"] == "x" * 10
    assert found["truncated"]


@weaver_test()
def test_the_python_program_runs_its_source_as_main():
    source = (
        "def main():\n"
        "    print('Running', __name__)\n"
        "\n"
        "if __name__ == '__main__':\n"
        "    main()\n"
    )

    found = _run(_python_program(source, 1000, "investigate.py"), _Spark())

    assert found == {"output": "Running __main__\n", "truncated": False, "error": None}


@weaver_test()
def test_a_python_traceback_names_the_source():
    found = _run(_python_program("1 / 0", 1000, "investigate.py"), _Spark())

    assert 'File "investigate.py", line 1' in found["error"]


@weaver_test()
def test_a_python_program_that_prints_nothing_succeeds_with_no_output():
    found = _run(_python_program("x = 1", 1000), _Spark())

    assert found == {"output": "", "truncated": False, "error": None}


@pytest.mark.parametrize(
    "source, failed",
    [
        ("import sys\nsys.exit()", False),
        ("import sys\nsys.exit(0)", False),
        ("import sys\nsys.exit(2)", True),
        ("raise SystemExit('stopped')", True),
    ],
)
@weaver_test()
def test_a_python_exit_status_decides_success(source, failed):
    found = _run(_python_program(source, 1000), _Spark())

    assert bool(found["error"]) is failed
    if failed:
        assert "SystemExit" in found["error"]


@weaver_test()
def test_the_python_program_keeps_no_more_than_its_limit_while_printing():
    namespace = {"spark": _Spark(), "emit": lambda value: None}

    exec(
        _python_program("for _ in range(10_000):\n    print('x' * 100)", 50),
        namespace,
    )

    assert sum(len(piece) for piece in namespace["_buffer"].kept) == 50
    assert namespace["_buffer"].truncated


@weaver_test()
def test_a_python_failure_after_long_output_keeps_the_limit_and_the_trace():
    found = _run(
        _python_program("print('x' * 100)\nraise ValueError('late')", 10),
        _Spark(),
    )

    assert found["output"] == "x" * 10
    assert found["truncated"]
    assert "ValueError: late" in found["error"]


@weaver_test()
def test_python_with_no_output_returns_an_empty_success(session):
    session.answer_python({"output": "", "truncated": False, "error": None})

    result = weaver.execute("python", "Lakehouse/Landing", "x = 1", session=session)

    assert result.output == ""
    assert not result.output_truncated


@weaver_test()
def test_python_runs_in_fabric_from_a_file(session, tmp_path):
    path = tmp_path / "investigate.py"
    path.write_text("print('rows')\n", encoding="utf-8")
    session.answer_python({"output": "rows\n", "truncated": False, "error": None})

    result = weaver.execute("python", "Lakehouse/Landing", file=path, session=session)

    (call,) = _calls(session, "python")
    assert "print('rows')" in call.body
    assert "_origin = 'investigate.py'" in call.body
    assert str(tmp_path) not in call.body
    assert call.detail["lakehouse"] == "Landing_Dev"
    assert result.output == "rows\n"
    assert result.result_sets == ()


@weaver_test()
def test_a_python_failure_shows_what_it_printed_first(session):
    session.answer_python(
        {"output": "started\n", "truncated": False, "error": "ZeroDivisionError"}
    )

    with pytest.raises(ExecuteError, match="(?s)started.*ZeroDivisionError"):
        weaver.execute("python", "Lakehouse/Landing", "1 / 0", session=session)


# --- DAX -----------------------------------------------------------------------


class _Model:
    def __init__(self, rows=None, error=None):
        self.queries = []
        self._rows = rows or []
        self._error = error

    def query_dax(self, query):
        self.queries.append(query)
        if self._error is not None:
            raise self._error
        return self._rows


@weaver_test()
def test_dax_queries_the_configured_model(session):
    model = _Model(rows=[{"[Value]": 1}, {"[Value]": 2}])
    session.answer_semantic_model("Sales Analytics", "Reporting_Dev", model)

    result = weaver.execute(
        "dax",
        "SemanticModel/Reporting",
        'EVALUATE ROW("Value", 1)',
        limit=1,
        session=session,
    )

    assert model.queries == ['EVALUATE ROW("Value", 1)']
    assert result.result_sets == (
        ResultSet(columns=("[Value]",), rows=((1,),), truncated=True),
    )


@weaver_test()
def test_a_dax_failure_says_what_power_bi_reported(session):
    from weaver.fabric.client import FabricError

    session.answer_semantic_model(
        "Sales Analytics", "Reporting_Dev", _Model(error=FabricError("Query (1, 10)"))
    )

    with pytest.raises(ExecuteError, match=r"Query \(1, 10\)"):
        weaver.execute("dax", "SemanticModel/Reporting", "EVALUATE x", session=session)


# --- what it refuses -----------------------------------------------------------


@pytest.mark.parametrize(
    "engine, item, message",
    [
        ("sql", "Warehouse/Curated", "engine must be one of"),
        ("tsql", "Lakehouse/Landing", "tsql runs against a Warehouse/Name"),
        ("spark-sql", "Warehouse/Curated", "against a Lakehouse/Name"),
        ("python", "Curated", "against a Lakehouse/Name"),
        ("dax", "Warehouse/Curated", "against a SemanticModel/Name"),
    ],
)
@weaver_test()
def test_an_engine_runs_against_its_own_kind_of_item(session, engine, item, message):
    with pytest.raises(CommandError, match=message):
        weaver.execute(engine, item, "select 1", session=session)
    assert session.calls == []


@pytest.mark.parametrize(
    "arguments, message",
    [
        ({}, "exactly one of command and file"),
        ({"command": "select 1", "file": "x.sql"}, "exactly one of command and file"),
        ({"command": "   "}, "nothing to execute"),
        ({"file": "missing.sql"}, "File not found"),
        ({"command": "select 1", "limit": 0}, "positive integer"),
        ({"command": "select 1", "limit": True}, "positive integer"),
    ],
)
@weaver_test()
def test_a_source_and_limit_are_required(
    session, tmp_path, monkeypatch, arguments, message
):
    monkeypatch.chdir(tmp_path)

    with pytest.raises(CommandError, match=message):
        weaver.execute("tsql", "Warehouse/Curated", session=session, **arguments)


# --- ownership and recording ---------------------------------------------------


@weaver_test()
def test_no_catalogue_is_needed_and_nothing_is_recorded(session):
    weaver.execute("tsql", "Warehouse/Curated", "select 1", session=session)

    assert WORKSPACE.catalogue is None
    assert [call.kind for call in session.calls] == ["tsql"]


@weaver_test()
def test_inside_a_workflow_execute_borrows_its_session(session):
    with weaver.workflow(session=session):
        weaver.execute("tsql", "Warehouse/Curated", "select 1")

    assert len(_calls(session, "tsql")) == 1
    assert not session.closed


@weaver_test()
def test_standalone_execute_closes_the_session_it_opened(monkeypatch, tmp_path):
    opened = []

    def session_for(workspace, **kwargs):
        opened.append(TestSession(workspace=workspace))
        return opened[-1]

    monkeypatch.setattr("weaver.sessions.host.session_for", session_for)
    monkeypatch.delitem(sys.modules, "notebookutils", raising=False)
    monkeypatch.chdir(tmp_path)

    weaver.execute("tsql", "Warehouse/Curated", "select 1", workspace="Sales Analytics")

    (created,) = opened
    assert _calls(created, "tsql")
    assert created.closed


# --- where the source runs -----------------------------------------------------


@weaver_test()
def test_a_desktop_sends_the_source_to_livy_once_with_the_lakehouse_attached(
    monkeypatch,
):
    from weaver.sessions.console import ConsoleSession

    seen = {}

    class _Scope:
        def require_spark_home(self, lakehouse):
            seen["attached"] = lakehouse

        def livy_run(self, source, **kwargs):
            seen.update(kwargs, source=source)
            return {"output": "", "truncated": False, "error": None}

    session = ConsoleSession(workspace=WORKSPACE)
    monkeypatch.setattr(session, "scope", lambda workspace=None: _Scope())
    monkeypatch.setattr(session, "foreground_livy", lambda scope: "livy")

    session.execute_source("emit(1)", lakehouse="Landing_Dev", name="execute.python")

    assert seen["attached"] == "Landing_Dev"
    assert seen["retry_submission"] is False
    assert seen["livy"] == "livy"


SALES_WORKSPACE_ID = "6f2c0d1e-0000-4000-8000-000000000001"
LANDING_ID = "a1b2c3d4-0000-4000-8000-000000000002"


def _notebook(monkeypatch, *, workspace_id, item_id, name):
    module = types.ModuleType("notebookutils")
    module.runtime = types.SimpleNamespace(
        context={
            "currentWorkspaceName": "Sales Analytics",
            "defaultLakehouseWorkspaceId": workspace_id,
            "defaultLakehouseId": item_id,
            "defaultLakehouseName": name,
        }
    )
    monkeypatch.setitem(sys.modules, "notebookutils", module)


class _Resolver:
    """Fabric's answer: Landing_Dev in Sales Analytics."""

    def __init__(self):
        self.resolved = []

    def resolve(self, item, *, item_type):
        from weaver.fabric.resources import Item

        self.resolved.append((item.name, item_type))
        return Item(
            id=LANDING_ID,
            name=item.name,
            type=item_type,
            workspace_id=SALES_WORKSPACE_ID,
        )


def _notebook_session(spark):
    from weaver.sessions.notebook import NotebookSession

    resolver = _Resolver()
    return NotebookSession(workspace=WORKSPACE, spark=spark, resolver=resolver), (
        resolver
    )


@weaver_test()
def test_a_notebook_runs_the_source_in_process(monkeypatch):
    # Fabric reports IDs in either case.
    _notebook(
        monkeypatch,
        workspace_id=SALES_WORKSPACE_ID.upper(),
        item_id=LANDING_ID,
        name="Landing_Dev",
    )
    spark = _Spark(frames={"select n": _Frame(["n"], [(1,), (2,)])})
    session, resolver = _notebook_session(spark)

    found = session.execute_source(
        _spark_sql_program(["select n"], 1),
        lakehouse="Landing_Dev",
        name="execute.spark_sql",
    )

    assert found == {"columns": ["n"], "rows": [[1]], "truncated": True, "error": None}
    assert resolver.resolved == [("Landing_Dev", "Lakehouse")]


@pytest.mark.parametrize(
    "attached, described",
    [
        (
            {"workspace_id": SALES_WORKSPACE_ID, "item_id": "other", "name": "Raw"},
            "Lakehouse 'Raw' (other)",
        ),
        (
            {"workspace_id": "elsewhere", "item_id": "copy", "name": "Landing_Dev"},
            "Lakehouse 'Landing_Dev' (copy)",
        ),
        (
            {
                "workspace_id": SALES_WORKSPACE_ID,
                "item_id": "copy",
                "name": "Landing_Dev",
            },
            "Lakehouse 'Landing_Dev' (copy)",
        ),
        (
            {"workspace_id": "elsewhere", "item_id": LANDING_ID, "name": "Landing_Dev"},
            f"Lakehouse 'Landing_Dev' ({LANDING_ID})",
        ),
        ({"workspace_id": "", "item_id": "", "name": "Landing_Dev"}, "no Lakehouse"),
        (
            {"workspace_id": "", "item_id": LANDING_ID, "name": "Landing_Dev"},
            f"Lakehouse 'Landing_Dev' ({LANDING_ID})",
        ),
    ],
    ids=[
        "another-lakehouse",
        "same-name-another-workspace",
        "same-name-another-item",
        "same-item-id-another-workspace",
        "no-attachment-metadata",
        "no-workspace-id",
    ],
)
@weaver_test()
def test_a_notebook_runs_only_on_the_attached_lakehouse_it_resolves(
    monkeypatch, attached, described
):
    _notebook(monkeypatch, **attached)
    spark = _Spark()
    session, _ = _notebook_session(spark)

    with pytest.raises(CommandError) as refused:
        session.execute_source("spark.sql('x')", lakehouse="Landing_Dev", name="x")

    assert f"attached to {described}" in str(refused.value)
    assert f"needs Lakehouse 'Landing_Dev' ({LANDING_ID})" in str(refused.value)
    assert spark.statements == []


# --- the command line ----------------------------------------------------------


def _parse(*words):
    from weaver_cli.main import build_parser

    return build_parser().parse_args(["execute", *words])


@weaver_test()
def test_the_source_option_leaves_the_subcommand_alone():
    args = _parse("tsql", "Warehouse/Curated", "--command", "select 1")

    assert args.command == "execute"
    assert args.source_text == "select 1"
    assert args.source_file is None


@pytest.mark.parametrize(
    "words",
    [
        ("tsql", "Warehouse/Curated"),
        ("tsql", "Warehouse/Curated", "--command", "x", "--file", "y.sql"),
        ("sql", "Warehouse/Curated", "--command", "x"),
        ("tsql", "Warehouse/Curated", "--command", "x", "--limit", "0"),
    ],
)
@weaver_test()
def test_the_parser_refuses_an_incomplete_command(words, capsys):
    with pytest.raises(SystemExit):
        _parse(*words)


@pytest.fixture
def executed(monkeypatch, desktop_credential):
    seen = {}

    @contextmanager
    def fake(engine, item, command=None, **kwargs):
        seen.update(engine=engine, item=item, command=command, **kwargs)
        if "error" in seen:
            raise seen["error"]
        yield _stream(
            (ResultSet(columns=("n",), rows=((1,), (2,)), truncated=True),),
            engine=engine,
            item=item,
            target="Curated_Dev",
            limit=2,
        )

    monkeypatch.setattr("weaver.operations.execute.execute_stream", fake)
    return seen


def _main(*words):
    from weaver_cli.main import main

    return main(
        ["execute", *words, "--workspace", "Sales Analytics", "--non-interactive"]
    )


@weaver_test()
def test_the_command_reaches_the_api(executed, capsys):
    status = _main("tsql", "Warehouse/Curated", "--command", "select n", "--limit", "2")

    assert status == 0
    assert (executed["engine"], executed["item"], executed["command"]) == (
        "tsql",
        "Warehouse/Curated",
        "select n",
    )
    assert executed["file"] is None
    assert executed["limit"] == 2
    assert "catalogue" not in executed


@weaver_test()
def test_json_is_the_only_thing_on_stdout(executed, capsys):
    status = _main("tsql", "Warehouse/Curated", "--command", "select n", "--json")

    document = json.loads(capsys.readouterr().out)
    assert status == 0
    assert document["status"] == "succeeded"
    assert document["result_sets"] == [
        {"columns": ["n"], "rows": [[1], [2]], "truncated": True}
    ]


@weaver_test()
def test_a_failure_in_json_is_json_and_exits_one(executed, capsys):
    executed["error"] = ExecuteError("T-SQL failed on Curated_Dev: boom")

    status = _main("tsql", "Warehouse/Curated", "--command", "select n", "--json")

    document = json.loads(capsys.readouterr().out)
    assert status == 1
    assert document == {
        "status": "failed",
        "error": {"message": "T-SQL failed on Curated_Dev: boom"},
    }


@weaver_test()
def test_the_table_says_when_it_stopped_at_the_limit(executed, capsys):
    _main("tsql", "Warehouse/Curated", "--command", "select n")

    out = capsys.readouterr().out
    assert out.splitlines()[:4] == ["n", "-", "1", "2"]
    assert "stopped at --limit 2" in out


@weaver_test()
def test_execute_runs_inside_a_session():
    from weaver_cli.shell import NOT_IN_A_SESSION

    assert "execute" not in NOT_IN_A_SESSION
