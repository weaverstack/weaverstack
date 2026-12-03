"""``Fault tolerance: continue | block | stop``: what one object's failure does.

A run's ``fault_tolerant`` option says whether a failure may be survived at all.
An object's declaration says how, for that object alone:

.. code-block:: text

    run option        declared     a failure of this object
    ────────────────  ───────────  ─────────────────────────────────────────────
    not tolerant      anything     stop: nothing new starts anywhere
    tolerant          (none)       continue, as a tolerant run always has
    tolerant          continue     dependants run on its last published state
    tolerant          block        its chain is pruned; other branches run
    tolerant          stop         nothing new starts anywhere

So the run option can make a run stricter than a declaration, never looser.

A pruned node is never dispatched and the run records nothing for it: its
``_.LoadStatus`` keeps its last real outcome, and Health reads the failed
ancestor from ancestry. The run report still lists it, with the failure that
caused it. A dependant that ran past a failed producer is noted in the run
report, in the words Health uses for it: ``load_ancestor_unestablished``.
Validations are never pruned: they check the data as it stands.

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
from test_run_cycle import SALES, Outcome, controlled, node, runner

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
from weaver.load_report import (
    FAILED,
    INVALID,
    PENDING,
    PRUNED,
    SKIPPED,
    SUCCEEDED,
)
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


def _fixture(tmp_path, value, *, folder=None) -> Path:
    root = tmp_path / "project"
    copytree(Path(__file__).parents[1] / "fixtures" / "build-lakehouse-item", root)
    for declared, document in (
        (value, root / "Lakehouse" / "Raw" / "Tables" / "DWG__Customer.py"),
        (folder, root / "Lakehouse" / "Raw" / "Files" / "Raw__CustomerCsv.py"),
    ):
        if declared is None:
            continue
        text = document.read_text(encoding="utf-8")
        document.write_text(
            text.replace("Lineage:", f"Fault tolerance: {declared}\n\nLineage:", 1),
            encoding="utf-8",
        )
    return root


def _recorded(tmp_path, value, *, folder=None):
    with prepare_repository(
        Location(_fixture(tmp_path, value, folder=folder).as_posix()),
        source_store=FilesystemStore(),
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
    tables, folders = _recorded(tmp_path, "block", folder="block")

    assert tables["ActiveCustomer"]["object_type"] == "view"
    assert tables["ActiveCustomer"]["fault_tolerance"] is None
    (customer,) = [row for row in folders if row["object_name"] == "CustomerCsv"]
    assert customer["fault_tolerance"] == "block"


@weaver_test()
def test_a_folder_that_declares_nothing_records_nothing(tmp_path):
    _tables, folders = _recorded(tmp_path, "block")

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
    """What the run report says of a node that read a failed load's last
    published state. Said once for the run, and never on the node itself,
    because the node's messages are what ``_.Log`` records."""

    name = result.by_node[node_id].logical_id or node_id
    assert all(
        message.code != LOAD_ANCESTOR_UNESTABLISHED
        for message in result.by_node[node_id].messages
    )
    return [
        message.message
        for message in result.messages
        if message.code == LOAD_ANCESTOR_UNESTABLISHED
        and message.message.startswith(f"{name} ran ")
    ]


@weaver_test()
def test_a_failed_block_producer_prunes_only_its_own_chain_behind_a_shared_barrier():
    seen = []
    dispatch = controlled({"first": Outcome(status=FAILED)})

    result = _barrier_run(first=FAULT_TOLERANCE_BLOCK).run(
        dispatch=dispatch, on_node=seen.append
    )

    statuses = {one.node_id: one.status for one in result.nodes}
    assert statuses == {
        "first": FAILED,
        "second": SUCCEEDED,
        # The refresh holds no data of the failed load, so it runs for the
        # reader of the producer that succeeded.
        "refresh": SUCCEEDED,
        "reads first": PRUNED,
        # Transitively: it reads a node the failure pruned.
        "after": PRUNED,
        "reads second": SUCCEEDED,
    }
    assert not {"reads first", "after"} & set(dispatch.seen)
    # Nothing reaches the record for a pruned node.
    assert {one.node_id for one in seen} == {
        "first",
        "second",
        "refresh",
        "reads second",
    }
    # The report names the failure that caused it, through the whole chain.
    for pruned in ("reads first", "after"):
        (said,) = result.by_node[pruned].messages
        assert said.code == "dependency_pruned"
        assert said.message == "Not run, and nothing recorded: first failed"
        assert said.detail == "first"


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
            assert one.status in (PENDING, PRUNED), one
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
    assert result.by_node["reads second"].status == PENDING


@weaver_test()
def test_a_failed_preparation_with_nothing_running_still_settles_its_readers():
    """``before_node`` failing on the only running chain settles everything
    beneath it, rather than leaving a reader undecided."""

    from weaver.run.runner import Lanes

    dispatch = controlled({})

    def before(node):
        if node.node_id == "a":
            raise LoadError("could not reset a")

    result = runner(
        nodes=[_declaring("a", None), _declaring("b", None)],
        edges=[("a", "b")],
        fault_tolerant=True,
    ).run(dispatch=dispatch, before_node=before, lanes=Lanes())

    assert result.by_node["a"].status == FAILED
    assert result.by_node["b"].status == SUCCEEDED
    assert dispatch.seen == ["b"]
    # Its preparation failed, so it published nothing and read nothing stale.
    assert _stale(result, "a") == []


@weaver_test()
def test_a_stop_in_preparation_starts_none_of_the_nodes_ready_beside_it():
    """The taller root prepares first, and its stop is decided before the
    root ready beside it starts."""

    from weaver.run.runner import Lanes

    dispatch = controlled({})

    def before(node):
        if node.node_id == "tall":
            raise LoadError("could not reset tall")

    result = runner(
        nodes=[
            _declaring("tall", FAULT_TOLERANCE_STOP),
            _declaring("below", None),
            _declaring("short", None),
        ],
        edges=[("tall", "below")],
        fault_tolerant=True,
    ).run(
        dispatch=dispatch,
        before_node=before,
        lanes=Lanes(),
    )

    assert result.by_node["tall"].status == FAILED
    assert result.by_node["short"].status == PENDING
    assert not result.by_node["short"].executed
    assert dispatch.seen == []


@weaver_test()
def test_an_unresolved_stop_starts_none_of_the_nodes_ready_beside_it():
    """A taller root is decided first, but starts only once every ready node is
    decided; a stop among them leaves it pending."""

    from weaver.run.runner import Lanes

    dispatch = controlled({})

    result = runner(
        nodes=[
            replace(_declaring("short", FAULT_TOLERANCE_STOP), primitive_object=None),
            _declaring("tall", None),
            _declaring("below", None),
        ],
        edges=[("tall", "below")],
        fault_tolerant=True,
    ).run(dispatch=dispatch, lanes=Lanes())

    assert result.by_node["short"].status == INVALID
    assert dispatch.seen == []
    assert result.by_node["tall"].status == PENDING
    assert result.by_node["below"].status == PENDING


@weaver_test()
def test_a_static_skip_beneath_a_failed_load_reads_nothing_stale():
    """Only a node that published read the failed load's last state."""

    from weaver.runtime.load_result import LoadResult

    dispatch = controlled(
        {
            "first": Outcome(status=FAILED),
            "after": LoadResult(succeeded=True, is_static_skip=True),
        }
    )

    result = runner(
        nodes=[_declaring("first", None), _declaring("after", None)],
        edges=[("first", "after")],
        fault_tolerant=True,
    ).run(dispatch=dispatch)

    assert result.by_node["after"].status == SKIPPED
    assert _stale(result, "after") == []


@weaver_test()
def test_a_joined_run_names_each_cause_with_its_catalogue():
    dispatch = controlled(
        {"blocks": Outcome(status=FAILED), "continues": Outcome(status=FAILED)}
    )

    from test_joined_run_representation import place

    from weaver.catalogue.state import Catalogue
    from weaver.run import Runner, RunRequest

    made = Runner(
        RunState.joined(
            place(label, Catalogue(rows={})) for label in ("Sales", "Reporting")
        ),
        RunRequest.load([SALES], fault_tolerant=True),
    )
    made._graph = RunGraph(
        nodes=(
            replace(_declaring("blocks", FAULT_TOLERANCE_BLOCK), owner="Sales"),
            replace(_declaring("pruned", None), owner="Reporting"),
            replace(_declaring("continues", None), owner="Sales"),
            replace(_declaring("stale", None), owner="Reporting"),
        ),
        edges=(("blocks", "pruned"), ("continues", "stale")),
        items=(SALES,),
    )

    result = made.run(dispatch=dispatch)

    assert set(dispatch.seen) == {"blocks", "continues", "stale"}

    (said,) = result.by_node["pruned"].messages
    assert said.message == "Not run, and nothing recorded: Sales: blocks failed"
    (stale,) = [
        message.message
        for message in result.messages
        if message.code == LOAD_ANCESTOR_UNESTABLISHED
    ]
    assert stale.startswith("Reporting: stale ran on what was last published: ")
    assert "Sales: continues" in stale


@weaver_test()
@pytest.mark.parametrize("declared", [None, "continue", "block", "stop"])
def test_an_intolerant_run_stops_whatever_is_declared(declared):
    dispatch = controlled({"first": Outcome(status=FAILED)})

    result = _barrier_run(first=declared, fault_tolerant=False, concurrency=1).run(
        dispatch=dispatch
    )

    assert dispatch.seen == ["first"]
    assert result.by_node["second"].status == PENDING
    assert result.by_node["reads first"].status in (PENDING, PRUNED)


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
def test_a_cycle_member_that_blocks_prunes_the_rest_of_the_cycle():
    dispatch = controlled({"a": Outcome(status=FAILED)})
    made = runner(
        nodes=[_declaring("a", FAULT_TOLERANCE_BLOCK), _declaring("b", None)],
        edges=[("a", "b"), ("b", "a")],
        fault_tolerant=True,
    )

    result = made.run(dispatch=dispatch)

    assert result.by_node["b"].status == PRUNED


@weaver_test()
def test_a_failed_refresh_prunes_its_readers_whatever_their_producers_declare():
    seen = []
    dispatch = controlled({"refresh": Outcome(status=FAILED)})

    result = _barrier_run(first=FAULT_TOLERANCE_CONTINUE).run(
        dispatch=dispatch, on_node=seen.append
    )

    for reader in ("reads first", "reads second", "after"):
        assert result.by_node[reader].status == PRUNED
        (said,) = result.by_node[reader].messages
        assert "Refresh" in said.message and "SQL endpoint failed" in said.message
    assert {one.node_id for one in seen} == {"first", "second", "refresh"}


@weaver_test()
def test_a_failed_publication_wait_prunes_its_readers():
    publication = node(
        "publish", primitive_kind="onelake_publication", primitive_object=None
    )
    dispatch = controlled({"publish": Outcome(status=FAILED)})
    made = runner(
        nodes=[_declaring("load", None), publication, _declaring("reader", None)],
        edges=[("load", "publish"), ("publish", "reader")],
        fault_tolerant=True,
    )

    seen = []
    result = made.run(dispatch=dispatch, on_node=seen.append)

    assert result.by_node["reader"].status == PRUNED
    assert "reader" not in dispatch.seen
    assert [one.node_id for one in seen] == ["load", "publish"]


@weaver_test()
def test_a_failed_producer_a_barrier_runs_past_does_not_prune_another_producer():
    """A load pruned beneath a block failure still lets the shared refresh run,
    so a reader of another producer behind it is not pruned."""

    dispatch = controlled({"root": Outcome(status=FAILED)})
    made = runner(
        nodes=[
            _declaring("root", FAULT_TOLERANCE_BLOCK),
            _declaring("first", None),
            _declaring("second", None),
            _refresh(),
            _declaring("reads first", None),
            _declaring("reads second", None),
        ],
        edges=[
            ("root", "first"),
            ("first", "refresh"),
            ("second", "refresh"),
            ("refresh", "reads first"),
            ("refresh", "reads second"),
        ],
        fault_tolerant=True,
    )
    made._graph = replace(
        made.graph,
        barrier_reads=(("first", "reads first"), ("second", "reads second")),
    )

    result = made.run(dispatch=dispatch)

    assert result.by_node["first"].status == PRUNED
    assert result.by_node["refresh"].status == SUCCEEDED
    assert result.by_node["reads second"].status == SUCCEEDED
    assert result.by_node["reads first"].status == PRUNED
    (said,) = result.by_node["reads first"].messages
    assert said.message == "Not run, and nothing recorded: root failed"


@weaver_test()
@pytest.mark.parametrize("concurrent", [False, True])
def test_a_pruned_chain_reports_the_same_whether_serial_or_concurrent(concurrent):
    from weaver.run.runner import Lanes

    dispatch = controlled({"first": Outcome(status=FAILED)})
    result = _barrier_run(first=FAULT_TOLERANCE_BLOCK).run(
        dispatch=dispatch, lanes=Lanes() if concurrent else None
    )

    assert result.by_node["after"].status == PRUNED
    assert result.status == "partially_succeeded"


# --- validations are never pruned ------------------------------------------------


def _validation(node_id: str):
    return node(
        node_id,
        logical_id=node_id,
        primitive_kind="python_validation",
        installed=node_id,
        role="test",
    )


@weaver_test()
@pytest.mark.parametrize(
    "declared", [FAULT_TOLERANCE_CONTINUE, FAULT_TOLERANCE_BLOCK, None]
)
def test_a_validation_on_a_failed_load_still_runs(declared):
    """It checks the data as it stands: what the failed load last published."""

    dispatch = controlled({"load": Outcome(status=FAILED)})
    made = runner(
        nodes=[_declaring("load", declared), _validation("check")],
        edges=[("load", "check")],
        fault_tolerant=True,
    )

    seen = []
    result = made.run(dispatch=dispatch, on_node=seen.append)

    assert "check" in dispatch.seen
    assert result.by_node["check"].status == SUCCEEDED
    assert "check" in {one.node_id for one in seen}


@weaver_test()
def test_a_validation_on_a_load_a_block_failure_pruned_still_runs():
    dispatch = controlled({"root": Outcome(status=FAILED)})
    made = runner(
        nodes=[
            _declaring("root", FAULT_TOLERANCE_BLOCK),
            _declaring("child", None),
            _validation("check"),
        ],
        edges=[("root", "child"), ("child", "check")],
        fault_tolerant=True,
    )

    result = made.run(dispatch=dispatch)

    assert result.by_node["child"].status == PRUNED
    assert result.by_node["check"].status == SUCCEEDED
    assert dispatch.seen == ["root", "check"]


@weaver_test()
@pytest.mark.parametrize("fault_tolerant", [True, False])
def test_a_validation_does_not_start_once_a_run_stops(fault_tolerant):
    dispatch = controlled({"load": Outcome(status=FAILED)})
    made = runner(
        nodes=[
            _declaring("load", FAULT_TOLERANCE_STOP),
            _declaring("other", None),
            _validation("check"),
            _validation("elsewhere"),
        ],
        edges=[("load", "check"), ("other", "elsewhere")],
        fault_tolerant=fault_tolerant,
        concurrency=1,
    )

    result = made.run(dispatch=dispatch)

    assert dispatch.seen == ["load"]
    assert result.by_node["check"].status == PENDING
    assert result.by_node["elsewhere"].status == PENDING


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


def _load_status_statements(prepared) -> list[str]:
    """Every ``_.LoadStatus`` write the run made, flushed and read back."""

    prepared.session.flush()
    return [
        statement
        for call in prepared.session.calls
        if call.kind == "tsql"
        for statement in call.body
        if "[_].[LoadStatus]" in statement
    ]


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
def test_a_block_producer_prunes_its_chain_and_an_independent_branch_completes(
    estate, dispatched
):
    prepared = estate(FAULT_TOLERANCE_BLOCK)
    dispatched.answers[ORDER] = RuntimeError("boom")

    report = _run(prepared, fault_tolerant=True)

    assert report.by_node[ORDER].status == FAILED
    assert report.by_node[DAILY].status == PRUNED
    assert report.by_node[SUMMARY].status == PRUNED
    assert report.by_node[EXPORT].status == SUCCEEDED
    assert {DAILY, SUMMARY}.isdisjoint(dispatched.calls)
    # Pruned nodes write nothing: no _.Log row and no _.LoadStatus row.
    for pruned in (DAILY, SUMMARY):
        with pytest.raises(AssertionError, match="no _.Log row"):
            _result_for(prepared, pruned)
        (said,) = report.by_node[pruned].messages
        assert "Lakehouse/Raw/Tables/Sales.Order failed" in said.message
    statuses = "\n".join(_load_status_statements(prepared))
    assert "N'Order'" in statuses and "N'Export'" in statuses
    assert "N'Daily'" not in statuses and "N'Summary'" not in statuses
    assert _result_for(prepared, EXPORT) == "Succeeded"


@weaver_test()
def test_a_continue_producer_is_read_past_and_the_report_says_so(estate, dispatched):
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
    # Health reads it from ancestry, so no _.Log row says it.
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
    assert stale == set()


@weaver_test()
def test_a_stop_producer_starts_nothing_new_in_a_tolerant_run(estate, dispatched):
    """Returned rather than raised: the run was tolerant, and reports."""

    prepared = estate(FAULT_TOLERANCE_STOP)
    dispatched.answers[ORDER] = RuntimeError("boom")

    report = _run(prepared, fault_tolerant=True, concurrency=1)

    assert dispatched.calls == [ORDER]
    assert report.by_node[EXPORT].status == PENDING
    assert report.by_node[DAILY].status in (PENDING, PRUNED)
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
