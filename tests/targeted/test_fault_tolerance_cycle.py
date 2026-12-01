"""``Fault tolerance: continue | block | stop``: what one object's failure does.

A run's ``fault_tolerant`` option says whether a failure may be survived at all.
An object's declaration says how, for that object alone:

.. code-block:: text

    run option        declared     a failure of this object
    ────────────────  ───────────  ─────────────────────────────────────────────
    not tolerant      anything     stop: nothing new starts anywhere
    tolerant          (none)       continue, as a tolerant run always has
    tolerant          continue     dependants run on its last published state
    tolerant          block        dependants are blocked; other branches run
    tolerant          stop         nothing new starts anywhere

So the run option can make a run stricter than a declaration, never looser.

A dependant that ran past a failed producer is recorded as having read stale
input, in the words Health already uses for it: ``load_ancestor_unestablished``.

Two layers. The Runner is driven over stated graphs, where a barrier shared by
two producers and a cycle can be drawn exactly. Then the whole path: the header
parsed, projected into the dictionaries, read back from the catalogue and
enforced by ``run_load`` over the canonical mixed estate, with the record
written through the Session.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from shutil import copytree

import pytest
from factories import (
    LOAD_PRODUCER,
    installed_catalogue,
    load_estate,
    load_estate_bindings,
)
from support.weaver_test import weaver_test
from support.workspaces import InventoryClient, given_workspace
from test_load_failure_cycle import (
    DAILY,
    EXPORT,
    ORDER,
    RAW,
    REFRESH,
    REPORTING,
    SUMMARY,
    Prepared,
    Refreshing,
    _log_statements,
    _result_for,
)
from test_run_cycle import Outcome, controlled, node, runner

from weaver.build_bundle.workflow import prepare_repository
from weaver.catalogue.projection import project_item_catalogue
from weaver.catalogue.tables import FOLDER_DICTIONARY, TABLE_DICTIONARY
from weaver.declaration import parse_item_repository
from weaver.declaration.metadata import (
    FAULT_TOLERANCE_BLOCK,
    FAULT_TOLERANCE_CONTINUE,
    FAULT_TOLERANCE_STOP,
    PYTHON,
    SQL,
    parse_document,
)
from weaver.declaration.model import WeaverItemId
from weaver.errors import LoadError, MetadataError, WeaverError
from weaver.health import LOAD_ANCESTOR_UNESTABLISHED
from weaver.load_report import BLOCKED, FAILED, PENDING, SUCCEEDED
from weaver.locations import Location
from weaver.operations.load import run_load
from weaver.run import RunState
from weaver.run.graph import RunGraph
from weaver.store import FilesystemStore

TABLE = """
Table ID: Sales.Ledger

Description: Ledger entries.

Lineage: The finance system.

Primary key: Entry id
"""

FOLDER = """
Folder ID: Sales.Return

Description: Regulatory return files.

Lineage: The finance system.

File key: "*.csv"
"""


def _declared(text: str, value=None, *, language: str = SQL):
    text = text.strip()
    if value is not None:
        text += f"\n\nFault tolerance: {value}"
    return parse_document(text, language=language)


# --- the declaration ----------------------------------------------------------


@weaver_test()
def test_an_object_that_declares_nothing_takes_the_runs_choice():
    assert _declared(TABLE).fault_tolerance is None
    assert _declared(FOLDER, language=PYTHON).fault_tolerance is None


@weaver_test()
@pytest.mark.parametrize("value", ["continue", "block", "stop"])
def test_a_table_and_a_folder_declare_each_value(value):
    assert _declared(TABLE, value).fault_tolerance == value
    assert _declared(FOLDER, value, language=PYTHON).fault_tolerance == value


@weaver_test()
@pytest.mark.parametrize("value", ["skip", "Block", "true", "[stop]", "abort"])
def test_any_other_value_is_refused_by_name(value):
    with pytest.raises(
        MetadataError, match="Fault tolerance must be continue, block or stop"
    ):
        _declared(TABLE, value)


@weaver_test()
def test_a_view_cannot_declare_it():
    view = TABLE.replace("Table ID", "View ID").replace("Primary key: Entry id", "")

    with pytest.raises(
        MetadataError, match="Fault tolerance belongs to Folder and Table"
    ):
        _declared(view, "block")


@weaver_test()
def test_an_invalid_value_stops_the_project_from_being_read(tmp_path):
    root = _fixture(tmp_path, "halt")

    with pytest.raises(WeaverError, match="Fault tolerance must be continue"):
        with prepare_repository(
            Location(root.as_posix()), source_store=FilesystemStore()
        ):
            pass


# --- what the catalogue records -------------------------------------------------

ITEM = WeaverItemId.parse("Lakehouse/Raw")


def _fixture(tmp_path, value) -> Path:
    root = tmp_path / "project"
    copytree(Path(__file__).parents[1] / "fixtures" / "build-lakehouse-item", root)
    if value is not None:
        document = root / "Lakehouse" / "Raw" / "Tables" / "DWG__Customer.py"
        text = document.read_text(encoding="utf-8")
        document.write_text(
            text.replace("Lineage:", f"Fault tolerance: {value}\n\nLineage:", 1),
            encoding="utf-8",
        )
    return root


def _recorded(tmp_path, value):
    with prepare_repository(
        Location(_fixture(tmp_path, value).as_posix()), source_store=FilesystemStore()
    ) as prepared:
        repository = prepared.repository
        owned = next(one for one in repository.items if one.identity == ITEM)
        projection = project_item_catalogue(
            repository, item=ITEM, retained=owned.documents
        )
        return (
            {row["object_name"]: row for row in projection.for_table(TABLE_DICTIONARY)},
            projection.for_table(FOLDER_DICTIONARY),
        )


@weaver_test()
@pytest.mark.parametrize("value", [None, "continue", "block", "stop"])
def test_the_table_dictionary_records_what_was_declared(tmp_path, value):
    """Null where nothing was declared: the run decides, and the row says so."""

    tables, _folders = _recorded(tmp_path, value)

    assert tables["Customer"]["fault_tolerance"] == value


@weaver_test()
def test_a_folder_records_it_and_a_view_records_nothing(tmp_path):
    tables, folders = _recorded(tmp_path, "block")

    assert tables["ActiveCustomer"]["object_type"] == "view"
    assert tables["ActiveCustomer"]["fault_tolerance"] is None
    assert folders
    assert {row["fault_tolerance"] for row in folders} == {None}


@weaver_test()
def test_an_older_catalogue_gains_the_column_in_place(tmp_path):
    """A catalogue built before the key existed keeps every row it holds."""

    from test_semantic_model_build_cycle import bundle_for, prepared
    from test_semantic_model_catalogue_cycle import ITEM as MODEL

    from weaver.build_bundle.workflow import BuildState
    from weaver.catalogue.connection import catalogue_connection
    from weaver.catalogue.state import (
        CHECKED_TABLES,
        Catalogue,
        read_catalogue_state,
    )

    _, repository, bindings, session, state = prepared(tmp_path)
    session.answer_tsql(
        "SELECT TABLE_NAME, COLUMN_NAME, IS_NULLABLE FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = N'_'",
        [
            {
                "TABLE_NAME": table.name,
                "COLUMN_NAME": table.public_name_of(column.name),
                "IS_NULLABLE": "NO" if column.not_null else "YES",
            }
            for table in CHECKED_TABLES
            for column in table.columns
            if column.name != "fault_tolerance"
        ],
    )

    catalogue = Catalogue.from_mapping(
        read_catalogue_state(catalogue_connection(session), (MODEL,)).to_mapping()
    )
    bundle = bundle_for(
        tmp_path,
        repository,
        bindings,
        BuildState(catalogue, state.target_inventories),
        "fault-tolerance-upgrade",
    )
    upgrade = next(
        action
        for _, _, action in bundle.plan.actions()
        if action.id == "upgrade-catalogue"
    )
    sql = bundle.store.read(bundle.location / upgrade.payload).decode()

    assert set(catalogue.schema_additions) == {
        ("TableDictionary", "Fault tolerance"),
        ("FolderDictionary", "Fault tolerance"),
    }
    for table in ("TableDictionary", "FolderDictionary"):
        assert (
            f"ALTER TABLE [_].[{table}] ADD [Fault tolerance] varchar(128) NULL;" in sql
        )
    assert "DROP " not in sql
    assert "DELETE FROM" not in sql


# --- the Runner, over stated graphs ---------------------------------------------


def _declaring(node_id: str, value: str | None, **kwargs):
    return replace(node(node_id, logical_id=node_id, **kwargs), fault_tolerance=value)


def _refresh(node_id: str = "refresh"):
    return node(node_id, primitive_kind="endpoint_refresh", primitive_object=None)


def _barrier_run(*, first: str | None, fault_tolerant: bool = True, **lanes):
    """Two producers behind one endpoint refresh, each read by its own consumer.

    .. code-block:: text

        first  ─┐               ┌─ reads first ── after
                ├─ refresh ─────┤
        second ─┘               └─ reads second

    The consumers' edges are from the refresh, which both producers share. Only
    the planned reads say which consumer reads which producer.
    """

    made = runner(
        nodes=[
            _declaring("first", first),
            _declaring("second", None),
            _refresh(),
            _declaring("reads first", None),
            _declaring("reads second", None),
            _declaring("after", None),
        ],
        edges=[
            ("first", "refresh"),
            ("second", "refresh"),
            ("refresh", "reads first"),
            ("refresh", "reads second"),
            ("reads first", "after"),
        ],
        fault_tolerant=fault_tolerant,
        **lanes,
    )
    made._graph = replace(
        made.graph,
        barrier_reads=(("first", "reads first"), ("second", "reads second")),
    )
    return made


def _stale(result, node_id: str) -> list[str]:
    return [
        message.message
        for message in result.by_node[node_id].messages
        if message.code == LOAD_ANCESTOR_UNESTABLISHED
    ]


@weaver_test()
def test_a_failed_block_producer_blocks_only_its_own_readers_behind_a_shared_barrier():
    dispatch = controlled({"first": Outcome(status=FAILED)})

    result = _barrier_run(first=FAULT_TOLERANCE_BLOCK).run(dispatch=dispatch)

    statuses = {one.node_id: one.status for one in result.nodes}
    assert statuses == {
        "first": FAILED,
        "second": SUCCEEDED,
        # The refresh holds no data of the failed load, so it runs for the
        # reader of the producer that succeeded.
        "refresh": SUCCEEDED,
        "reads first": BLOCKED,
        "after": BLOCKED,
        "reads second": SUCCEEDED,
    }
    assert "first" in result.by_node["reads first"].messages[0].message
    assert not {"reads first", "after"} & set(dispatch.seen)


@weaver_test()
def test_a_failed_continue_producer_is_read_past_and_its_readers_say_so():
    dispatch = controlled({"first": Outcome(status=FAILED)})

    result = _barrier_run(first=FAULT_TOLERANCE_CONTINUE).run(dispatch=dispatch)

    assert result.by_node["reads first"].status == SUCCEEDED
    assert result.by_node["after"].status == SUCCEEDED
    # Each names the failed load its input came from, directly or through
    # another load that read it.
    for reader in ("reads first", "after"):
        (said,) = _stale(result, reader)
        assert "the last load of first failed" in said
    assert _stale(result, "reads second") == []
    assert _stale(result, "refresh") == []


@weaver_test()
def test_an_undeclared_producer_in_a_tolerant_run_continues_as_before():
    dispatch = controlled({"first": Outcome(status=FAILED)})

    result = _barrier_run(first=None).run(dispatch=dispatch)

    assert {one.node_id for one in result.nodes if one.status == SUCCEEDED} == {
        "second",
        "refresh",
        "reads first",
        "reads second",
        "after",
    }
    assert _stale(result, "reads first")


@weaver_test()
@pytest.mark.parametrize("concurrent", [False, True])
def test_a_failed_stop_producer_starts_nothing_new_in_a_tolerant_run(concurrent):
    """One lane, so the failure settles before anything else could start."""

    from weaver.run.runner import Lanes

    dispatch = controlled({"first": Outcome(status=FAILED)})
    lanes = Lanes(spark=1, warehouse=1, other=1) if concurrent else None

    result = _barrier_run(first=FAULT_TOLERANCE_STOP, concurrency=1).run(
        dispatch=dispatch, lanes=lanes
    )

    assert dispatch.seen == ["first"]
    assert result.by_node["first"].status == FAILED
    for one in result.nodes:
        if one.node_id != "first":
            assert one.status in (PENDING, BLOCKED), one
            assert not one.executed


@weaver_test()
def test_a_stop_lets_what_is_running_finish_and_settle():
    """In parallel, what started before the failure settled still settles."""

    import threading

    from weaver.run.runner import Lanes

    started = threading.Barrier(2)

    def dispatch(node, **asked):
        if node.node_id in ("first", "second"):
            started.wait(timeout=5)
        return Outcome(status=FAILED) if node.node_id == "first" else Outcome()

    result = _barrier_run(first=FAULT_TOLERANCE_STOP).run(
        dispatch=dispatch, lanes=Lanes()
    )

    assert result.by_node["first"].status == FAILED
    assert result.by_node["second"].status == SUCCEEDED
    assert result.by_node["second"].executed
    # Nothing new started: the refresh both readers wait on was never begun.
    assert result.by_node["refresh"].status == PENDING
    assert result.by_node["reads second"].status in (PENDING, BLOCKED)


@weaver_test()
@pytest.mark.parametrize("declared", [None, "continue", "block", "stop"])
def test_an_intolerant_run_stops_whatever_is_declared(declared):
    dispatch = controlled({"first": Outcome(status=FAILED)})

    result = _barrier_run(first=declared, fault_tolerant=False, concurrency=1).run(
        dispatch=dispatch
    )

    assert dispatch.seen == ["first"]
    assert result.by_node["second"].status == PENDING
    assert result.by_node["reads first"].status in (PENDING, BLOCKED)


@weaver_test()
def test_a_cycle_still_runs_each_member_once_around_a_blocking_failure():
    """The edge that closes the cycle is left out, so its reader reads what the
    other member last left, and a failure there blocks only what follows it."""

    dispatch = controlled({"b": Outcome(status=FAILED)})
    made = runner(
        nodes=[
            _declaring("a", None),
            _declaring("b", FAULT_TOLERANCE_BLOCK),
            _declaring("c", None),
        ],
        edges=[("a", "b"), ("b", "a"), ("a", "c")],
        fault_tolerant=True,
    )

    result = made.run(dispatch=dispatch)

    assert dispatch.seen == ["a", "b", "c"]
    assert result.by_node["a"].status == SUCCEEDED
    assert result.by_node["b"].status == FAILED
    assert result.by_node["c"].status == SUCCEEDED
    # ``a`` ran before ``b`` failed, on what ``b`` last left; nothing calls it
    # stale on a failure that had not happened yet.
    assert _stale(result, "a") == []


@weaver_test()
def test_a_cycle_member_that_blocks_holds_back_the_rest_of_the_cycle():
    dispatch = controlled({"a": Outcome(status=FAILED)})
    made = runner(
        nodes=[_declaring("a", FAULT_TOLERANCE_BLOCK), _declaring("b", None)],
        edges=[("a", "b"), ("b", "a")],
        fault_tolerant=True,
    )

    result = made.run(dispatch=dispatch)

    assert result.by_node["b"].status == BLOCKED


@weaver_test()
def test_a_failed_refresh_blocks_its_readers_whatever_their_producers_declare():
    dispatch = controlled({"refresh": Outcome(status=FAILED)})

    result = _barrier_run(first=FAULT_TOLERANCE_CONTINUE).run(dispatch=dispatch)

    assert result.by_node["reads first"].status == BLOCKED
    assert result.by_node["reads second"].status == BLOCKED


# --- the whole path: declared, built, read back, enforced, recorded ---------------


def _estate(tmp_path, declared: str | None):
    """The canonical mixed estate, with ``Sales.Order`` declaring ``declared``.

    .. code-block:: text

        Sales.Order ── Sales.Daily
                    └─ refresh ── Sales.Summary
        Sales.Export
    """

    root = tmp_path / "repository"
    load_estate(root)
    if declared is not None:
        document = root / LOAD_PRODUCER / "Tables" / "Sales__Order.py"
        text = document.read_text(encoding="utf-8")
        document.write_text(
            text.replace("Schema:", f"Fault tolerance: {declared}\nSchema:", 1),
            encoding="utf-8",
        )
    return parse_item_repository(Location(str(root)))


@pytest.fixture
def estate(tmp_path):
    """Build ``Sales.Order`` with a declaration, as the test parametrises it."""

    from support.sessions import given_session

    def made(declared: str | None) -> Prepared:
        workspace = given_workspace(catalogue="Warehouse/Weaver_LH")
        resolver = Refreshing(
            workspace,
            client=InventoryClient(
                workspace.workspace,
                [("Lakehouse", name) for name in ("Weaver_LH", "Raw_LH")],
            ),
            base_url=Path(tmp_path).as_posix(),
        )
        opened = given_session(
            workspace=workspace,
            resolver=resolver,
            store=FilesystemStore(),
            executes_here=True,
        )
        return Prepared(
            catalogue=installed_catalogue(
                _estate(tmp_path, declared), load_estate_bindings(), session=opened
            ),
            workspace=workspace,
            session=opened,
        )

    return made


@pytest.fixture
def dispatched(monkeypatch):
    """Answer each node by id, as ``test_load_failure_cycle`` does."""

    import weaver.run as module
    from weaver.load_report import LoadResult

    answers: dict = {}
    calls: list[str] = []

    def dispatch(node, **asked):
        calls.append(node.node_id)
        answer = answers.get(node.node_id, LoadResult(succeeded=True, rows_read=1))
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(module, "dispatch_primitive", dispatch)
    dispatch.answers = answers
    dispatch.calls = calls
    return dispatch


def _run(prepared, *, fault_tolerant: bool, concurrency=None):
    return run_load(
        prepared.session,
        workspace=prepared.workspace,
        state=RunState(catalogue=prepared.catalogue),
        items=(RAW, REPORTING),
        fault_tolerant=fault_tolerant,
        dry_run=False,
        concurrency=concurrency,
    )


@weaver_test()
def test_the_declaration_reaches_the_run_graph_from_the_catalogue(estate):
    prepared = estate(FAULT_TOLERANCE_BLOCK)

    from weaver.run import Runner, RunRequest

    graph = Runner(
        RunState(catalogue=prepared.catalogue),
        RunRequest.load((RAW, REPORTING), fault_tolerant=True),
    ).graph

    assert isinstance(graph, RunGraph)
    assert graph.by_id[ORDER].fault_tolerance == FAULT_TOLERANCE_BLOCK
    assert graph.by_id[DAILY].fault_tolerance is None
    # Summary reads Order through the endpoint, so its edge is from the refresh.
    assert (ORDER, SUMMARY) in graph.barrier_reads
    assert ORDER not in graph.upstream(SUMMARY)


@weaver_test()
def test_a_block_producer_blocks_its_readers_and_an_independent_branch_completes(
    estate, dispatched
):
    prepared = estate(FAULT_TOLERANCE_BLOCK)
    dispatched.answers[ORDER] = RuntimeError("boom")

    report = _run(prepared, fault_tolerant=True)

    assert report.by_node[ORDER].status == FAILED
    assert report.by_node[DAILY].status == BLOCKED
    assert report.by_node[SUMMARY].status == BLOCKED
    assert report.by_node[EXPORT].status == SUCCEEDED
    assert {DAILY, SUMMARY}.isdisjoint(dispatched.calls)
    assert _result_for(prepared, DAILY) == "Blocked"
    assert _result_for(prepared, SUMMARY) == "Blocked"
    assert _result_for(prepared, EXPORT) == "Succeeded"


@weaver_test()
def test_a_continue_producer_is_read_past_and_the_readers_are_recorded_stale(
    estate, dispatched
):
    prepared = estate(FAULT_TOLERANCE_CONTINUE)
    dispatched.answers[ORDER] = RuntimeError("boom")

    report = _run(prepared, fault_tolerant=True)

    assert report.by_node[ORDER].status == FAILED
    for reader in (DAILY, SUMMARY):
        assert reader in dispatched.calls
        assert report.by_node[reader].status == SUCCEEDED
        (said,) = _stale(report, reader)
        assert "the last load of Lakehouse/Raw/Tables/Sales.Order failed" in said
    assert _stale(report, EXPORT) == []
    # The record says it too, in each reader's _.Log row and in no other.
    rows = [
        row
        for statement in _log_statements(prepared)
        for row in statement.split("),\n")
    ]
    stale = {
        node
        for row in rows
        if "ran on what was last published" in row
        for node in (ORDER, DAILY, EXPORT, REFRESH, SUMMARY)
        if node in row
    }
    assert stale == {DAILY, SUMMARY}


@weaver_test()
def test_a_stop_producer_starts_nothing_new_in_a_tolerant_run(estate, dispatched):
    """Returned rather than raised: the run was tolerant, and reports."""

    prepared = estate(FAULT_TOLERANCE_STOP)
    dispatched.answers[ORDER] = RuntimeError("boom")

    report = _run(prepared, fault_tolerant=True, concurrency=1)

    assert dispatched.calls == [ORDER]
    assert report.by_node[EXPORT].status == PENDING
    assert report.by_node[DAILY].status in (PENDING, BLOCKED)
    assert _result_for(prepared, EXPORT) == "Pending"


@weaver_test()
def test_no_declaration_in_a_tolerant_run_continues_as_today(estate, dispatched):
    prepared = estate(None)
    dispatched.answers[ORDER] = RuntimeError("boom")

    report = _run(prepared, fault_tolerant=True)

    assert {DAILY, REFRESH, SUMMARY, EXPORT} <= set(dispatched.calls)
    assert report.by_node[SUMMARY].status == SUCCEEDED


@weaver_test()
@pytest.mark.parametrize("declared", [None, FAULT_TOLERANCE_CONTINUE])
def test_an_intolerant_run_stops_and_raises_whatever_is_declared(
    estate, dispatched, declared
):
    prepared = estate(declared)
    dispatched.answers[ORDER] = RuntimeError("boom")

    with pytest.raises(LoadError) as raised:
        _run(prepared, fault_tolerant=False, concurrency=1)

    assert dispatched.calls == [ORDER]
    assert raised.value.report.by_node[EXPORT].status == PENDING
