"""What ``weaver.health`` reads, and what it does not.

Health answers from the catalogue, the statistics behind its current load
state, and each selected target's physical state. It runs no authored code, so it opens no
Livy session, and these hold it to that against a `TestSession`, which records
every crossing a host was asked to make.

The bounded read is its own claim: ``_.LoadStatistic`` accumulates, so what
health asks of it is the rows behind current ``_.LoadStatus`` state and no
more.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from factories import document_id, installation_row, registry_row
from support.weaver_test import weaver_test
from support.workspaces import given_workspace

from weaver.catalogue.history import LoadHistory, read_load_history
from weaver.catalogue.state import Catalogue
from weaver.catalogue.tables import (
    INSTALLATION,
    LOAD_STATISTIC,
    LOAD_STATUS,
    LOG,
    MIRROR,
    REGISTRY,
    TEST_STATUS,
)
from weaver.declaration.model import WeaverItemId
from weaver.errors import CommandError
from weaver.health import current_load, load_activity
from weaver.operations.health import HEALTH_TABLES, SOURCE_TABLES, run_health
from weaver.operations.mirror import mirrored_source
from weaver.sessions.testing import TestSession
from weaver.targets import PhysicalTargetRef

RAW = "Lakehouse/Raw"
REPORTING = "Warehouse/Reporting"
RAW_LH = PhysicalTargetRef("lakehouse", "Raw_LH")
REPORTING_WH = PhysicalTargetRef("warehouse", "Reporting_WH")

NOW = datetime(2026, 4, 23, 12, 0, tzinfo=timezone.utc)


# --- what a request may name --------------------------------------------------


def _installed_catalogue() -> Catalogue:
    return Catalogue(
        rows={
            WeaverItemId.parse(RAW): {
                INSTALLATION.name: (installation_row(RAW, "Raw_LH"),),
                REGISTRY.name: (
                    registry_row(document_id(f"{RAW}/Tables/Sales.Order")),
                ),
            }
        }
    )


def _two_item_catalogue() -> Catalogue:
    """Two installed items, each with one load in the same window.

    They share a schema and an object name, so activity that filtered on those
    alone would carry both whichever item was selected.
    """

    return Catalogue(
        rows={
            WeaverItemId.parse(RAW): {
                INSTALLATION.name: (installation_row(RAW, "Raw_LH"),),
                REGISTRY.name: (
                    registry_row(document_id(f"{RAW}/Tables/Sales.Order")),
                ),
            },
            WeaverItemId.parse(REPORTING): {
                INSTALLATION.name: (installation_row(REPORTING, "Reporting_WH"),),
                REGISTRY.name: (registry_row(document_id(f"{REPORTING}/Sales.Order")),),
            },
        },
        load_history=LoadHistory(
            statistics=(
                _statistic("Sales", "Order"),
                _statistic("Sales", "Order", item=REPORTING),
            ),
        ),
    )


@weaver_test()
def test_no_item_means_every_target_the_catalogue_binds():
    report = _health(_installed_catalogue())

    assert report.targets == (str(RAW_LH),)


@weaver_test()
def test_one_item_reports_on_the_target_it_is_installed_in():
    """Resolved through `_.Installation`, as a load resolves it."""

    report = _health(_installed_catalogue(), items=(WeaverItemId.parse(RAW),))

    assert report.targets == (str(RAW_LH),)


@weaver_test()
def test_an_item_selection_bounds_the_activity_the_report_carries():
    """`--item` scopes the whole report, so unselected activity is not in it."""

    report = _health(_two_item_catalogue(), items=(WeaverItemId.parse(RAW),))

    assert [each.object_id for each in report.load_activity] == [
        f"{RAW}/Tables/Sales.Order"
    ]


@weaver_test()
def test_no_item_selection_carries_every_items_activity():
    report = _health(_two_item_catalogue())

    assert {each.object_id for each in report.load_activity} == {
        f"{RAW}/Tables/Sales.Order",
        f"{REPORTING}/Sales.Order",
    }


@weaver_test()
def test_an_item_with_no_installation_is_an_ordinary_command_error():
    with pytest.raises(CommandError, match="has no installation"):
        _health(_installed_catalogue(), items=(WeaverItemId.parse(REPORTING),))


@weaver_test()
def test_the_refusal_lists_what_is_installed():
    with pytest.raises(CommandError, match=f"Installed: {RAW}"):
        _health(_installed_catalogue(), items=(WeaverItemId.parse(REPORTING),))


def _health(catalogue, *, items=()):
    """One health report over a catalogue this test wrote, reading no estate."""

    from unittest.mock import patch

    workspace = given_workspace(catalogue="Warehouse/Weaver")
    with patch(
        "weaver.catalogue.state.read_installed_catalogue", return_value=catalogue
    ):
        return run_health(
            TestSession(workspace=workspace),
            workspace=workspace,
            items=items,
            as_of=NOW,
            generated_at=NOW,
            inventories=False,
        )


# --- bounded history ----------------------------------------------------------


class _Connection:
    """A catalogue connection that answers from configured rows.

    It records every statement, so a claim about what health asked the Warehouse
    for is a claim about the query rather than about a result somebody arranged
    in Python.
    """

    def __init__(self, *, shape=(), rows=None) -> None:
        self.shape = {table.name.casefold(): {} for table in shape}
        self.answers = rows or []
        self.statements: list[str] = []

    def columns_of(self, table):
        return self.shape.get(table.name.casefold())

    def rows(self, statement: str):
        self.statements.append(statement)
        for match, answer in self.answers:
            if match in statement:
                return answer
        return []

    def asked_for(self, fragment: str) -> str:
        """The one statement carrying ``fragment``, or a failure naming them all."""

        found = [each for each in self.statements if fragment in each]
        assert len(found) == 1, (fragment, self.statements)
        return found[0]


def _history_connection(*, statistics=(), workflow="workflow-1", statuses=()):
    """A Warehouse holding current load state and the statistics behind it."""

    return _Connection(
        shape=(LOAD_STATUS, LOAD_STATISTIC),
        rows=[
            ("GROUP BY", list(statuses) or [_status(workflow=workflow)]),
            (
                LOAD_STATISTIC.name,
                list(statistics) or [_statistic("Sales", "Order", workflow=workflow)],
            ),
        ],
    )


def _status(
    *, result="Succeeded", workflow="workflow-1", rows=1, started=None, completed=None
):
    """One grouped ``_.LoadStatus`` row, as the summary aggregate returns it."""

    return {
        "result": result,
        "workflow_id": workflow,
        "row_count": rows,
        "started_datetime": started,
        "completed_datetime": completed,
    }


@weaver_test()
def test_an_absent_status_table_reads_as_no_activity():
    """Bootstrap: nothing has settled a load, so there is nothing to report."""

    assert read_load_history(_Connection()) is None


def _state(name, result, workflow, *, started=None, completed=None):
    from types import SimpleNamespace

    from weaver.health import RuntimeStatus

    identity = document_id(f"Warehouse/Reporting/{name}")
    status = RuntimeStatus(identity, result, workflow, started, completed)
    return SimpleNamespace(identity=identity), status


@weaver_test()
def test_current_load_summarises_only_the_subjects_it_is_given():
    """A View a build records is not a Load subject, so it is not counted."""

    order, order_status = _state(
        "Sales.Order",
        "succeeded",
        "workflow-1",
        started=NOW - timedelta(minutes=6),
        completed=NOW - timedelta(minutes=1),
    )
    blocked, blocked_status = _state(
        "Sales.Line", "blocked", "workflow-2", completed=NOW
    )
    view, view_status = _state(
        "Sales.Summary", "succeeded", "workflow-3", completed=NOW + timedelta(hours=1)
    )
    statuses = {
        order.identity: order_status,
        blocked.identity: blocked_status,
        view.identity: view_status,
    }

    window = current_load(statuses, (order, blocked))

    assert window.counts == {"succeeded": 1, "blocked": 1}
    assert window.workflow_ids == ("workflow-1", "workflow-2")
    assert window.started_at == NOW - timedelta(minutes=6)
    assert window.completed_at == NOW


@weaver_test()
def test_the_engine_matches_the_statistics_against_current_state():
    """The five-column match is in the statement: nothing reads the table whole."""

    connection = _history_connection()

    read_load_history(connection)

    statement = connection.asked_for(LOAD_STATISTIC.name)
    assert "WHERE EXISTS" in statement
    for name in ("workflow_id", "item_type", "item_name", "schema_name", "object_name"):
        assert f"[{LOAD_STATUS.public_name_of(name)}]" in statement


@weaver_test()
def test_the_statistics_are_ordered_and_uncapped():
    """The match is the bound, so nothing takes a prefix of the estate."""

    connection = _history_connection()

    read_load_history(connection)

    statement = connection.asked_for(LOAD_STATISTIC.name)
    assert "TOP" not in statement
    assert statement.index("ORDER BY") > statement.index("WHERE")


@weaver_test()
def test_a_bounded_read_needs_an_order_to_be_the_same_prefix_twice():
    from weaver.catalogue.reader import read_table

    with pytest.raises(ValueError, match="needs an order"):
        read_table(_Connection(shape=(LOAD_STATISTIC,)), LOAD_STATISTIC, top=5)


@weaver_test()
def test_activity_names_the_target_each_object_is_installed_in():
    """A statistic row holds logical identity; where it lives is Installation's."""

    history = read_load_history(
        _history_connection(statistics=[_statistic("Sales", "Order")])
    )
    bound = {WeaverItemId.parse(RAW): RAW_LH}

    found = load_activity(history, targets=bound)

    assert found[0].object_id == f"{RAW}/Tables/Sales.Order"
    assert found[0].target == "Lakehouse/Raw_LH"


@weaver_test()
def test_a_null_duration_survives_the_conversion():
    history = read_load_history(
        _history_connection(statistics=[_statistic("Sales", "Order", duration=None)])
    )

    found = load_activity(history)

    assert found[0].duration_ms is None
    assert found[0].rows_read == 0


@weaver_test()
def test_a_catalogue_read_with_no_window_reports_no_activity():
    assert current_load({}, ()) is None
    assert load_activity(None) == ()


def _statistic(
    schema,
    name,
    *,
    item=RAW,
    workflow="workflow-1",
    read=0,
    duration=1200,
    started=None,
    completed=None,
):
    """One ``_.LoadStatistic`` row, keyed as its item's catalogue keys it."""

    owner = WeaverItemId.parse(item)
    schema = schema if owner.item_type == "Warehouse" else f"Tables/{schema}"
    return {
        "load_statistic_sk": f"{item}/{schema}.{name}",
        "workflow_id": workflow,
        "item_type": owner.item_type,
        "item_name": owner.item_name,
        "schema_name": schema,
        "object_name": name,
        "started_datetime": started,
        "completed_datetime": completed,
        "duration_milliseconds": duration,
        "rows_read": read,
        "rows_inserted": None,
        "rows_updated": None,
        "rows_deleted": None,
        "rows_rejected": None,
        "is_reload": False,
        "is_static_skip": False,
    }


# --- what health reaches for --------------------------------------------------


@weaver_test()
def test_health_materialises_the_tables_it_consults_and_no_others():
    """Each table is a round trip, so one nothing consults is one nobody needed."""

    assert [table.name for table in HEALTH_TABLES] == [
        "Installation",
        "Registry",
        "TableDictionary",
        "FolderDictionary",
        "TestDictionary",
        "Dependency",
        "SemanticModel",
        "SemanticModelTable",
        "SemanticModelTest",
        "Shortcut",
        "Mirror",
        "LoadStatus",
        "TestStatus",
    ]


@weaver_test()
def test_health_reads_no_dictionary_of_columns_or_keys():
    """Nothing health decides asks what an object's columns or keys are."""

    from weaver.catalogue.tables import (
        COLUMN_DICTIONARY,
        FOREIGN_KEY_DICTIONARY,
        KEY_DICTIONARY,
        SCHEMA_DICTIONARY,
    )

    unread = {
        SCHEMA_DICTIONARY,
        COLUMN_DICTIONARY,
        KEY_DICTIONARY,
        FOREIGN_KEY_DICTIONARY,
    }
    assert unread.isdisjoint(HEALTH_TABLES)


@weaver_test()
def test_health_reads_no_history_table_whole():
    assert LOG not in HEALTH_TABLES
    assert LOAD_STATISTIC not in HEALTH_TABLES


class _Batched(_Connection):
    """A connection that reads statements together, as a TDS batch does."""

    def __init__(self, **given) -> None:
        super().__init__(**given)
        self.batches: list[list[str]] = []

    def row_sets(self, statements):
        self.batches.append(list(statements))
        return tuple(self.rows(statement) for statement in statements)


def _logged_failure() -> dict:
    return {
        "log_sk": "1",
        "workflow_id": "workflow-1",
        "task_type": "load",
        "target_type": "Lakehouse",
        "target_name": "Raw_LH",
        "schema_name": "Tables/Sales",
        "object_name": "Order",
        "result": "Error",
        "message": "KeyError: 'Region'",
        "details": None,
    }


def _current(table, name, *, result, workflow="workflow-1", item=RAW) -> dict:
    """One current ``_.LoadStatus`` or ``_.TestStatus`` row, as read over TDS."""

    item = WeaverItemId.parse(item)
    return {
        "item_type": item.item_type,
        "item_name": item.item_name,
        "schema_name": "Tables/Sales",
        "object_name": name,
        "workflow_id": workflow,
        "result": result,
    }


def _estate_connection(*, loads=(), tests=(), log=(), mirrored=()):
    """A catalogue Warehouse whose current state is the rows given."""

    item = WeaverItemId.parse(RAW)
    return _Batched(
        shape=(*HEALTH_TABLES, LOAD_STATISTIC, LOG),
        rows=[
            ("FROM [_].[LoadStatistic]", []),
            ("FROM [_].[Log]", list(log)),
            ("FROM [_].[LoadStatus]", list(loads)),
            ("FROM [_].[TestStatus]", list(tests)),
            ("FROM [_].[Installation]", [installation_row(item, "Raw_LH")]),
            (
                "FROM [_].[Mirror]",
                [
                    {
                        "item_type": item.item_type,
                        "item_name": item.item_name,
                        "schema_name": "Tables/Sales",
                        "object_name": name,
                        "source_workspace_name": "Prod",
                        "source_target_name": "Prod_LH",
                        "source_schema_name": "Tables/Sales",
                        "source_object_name": name,
                        "physical_type": "table",
                    }
                    for name in mirrored
                ],
            ),
        ],
    )


def _log_statements(connection) -> list[str]:
    return [each for each in connection.statements if "[_].[Log]" in each]


@weaver_test()
def test_a_settled_estate_reads_no_log():
    """``_.Log`` grows without bound; with nothing to explain it is not read."""

    from weaver.catalogue.state import read_installed_catalogue

    connection = _estate_connection(
        loads=(
            _current(LOAD_STATUS, "Order", result="Succeeded"),
            _current(LOAD_STATUS, "Line", result="Skipped"),
            _current(LOAD_STATUS, "Region", result="Pending"),
        ),
        tests=(_current(TEST_STATUS, "Integrity", result="Succeeded"),),
    )

    catalogue = read_installed_catalogue(
        connection, tables=HEALTH_TABLES, load_history=True
    )

    assert _log_statements(connection) == []
    assert len(connection.batches) == 1
    assert catalogue.load_history.evidence == ()


@weaver_test()
def test_a_failure_reads_only_its_own_log_rows_through_its_installation():
    """One query, keyed by task, workflow, the installed target and the object,
    for rows that did not succeed. No text in ``Details`` is searched."""

    from weaver.catalogue.state import read_installed_catalogue

    connection = _estate_connection(
        loads=(
            _current(LOAD_STATUS, "Order", result="Error"),
            _current(LOAD_STATUS, "Line", result="Succeeded"),
        ),
        tests=(
            _current(TEST_STATUS, "Integrity", result="Failed", workflow="workflow-2"),
        ),
        log=(_logged_failure(),),
    )

    catalogue = read_installed_catalogue(
        connection, tables=HEALTH_TABLES, load_history=True
    )

    (statement,) = _log_statements(connection)
    assert "LIKE" not in statement and "EXISTS" not in statement
    assert "[Result] NOT IN (N'Succeeded', N'Skipped')" in statement
    assert (
        "([Task type] = N'load' AND [Workflow ID] = N'workflow-1' "
        "AND [Target type] = N'Lakehouse' AND [Target name] = N'Raw_LH' "
        "AND [Schema name] = N'Tables/Sales' AND [Object name] = N'Order')"
    ) in statement
    assert (
        "([Task type] = N'test' AND [Workflow ID] = N'workflow-2' "
        "AND [Target type] = N'Lakehouse' AND [Target name] = N'Raw_LH' "
        "AND [Schema name] = N'Tables/Sales' AND [Object name] = N'Integrity')"
    ) in statement
    assert "N'Line'" not in statement
    # Read after current state, which says what to ask for.
    assert len(connection.batches) == 2 and connection.batches[1] == [statement]
    assert catalogue.load_history.evidence[0]["message"] == "KeyError: 'Region'"
    # Read through the catalogue's vocabulary, as every other table is.
    assert catalogue.load_history.evidence[0]["result"] == "error"


@weaver_test()
def test_log_rows_are_ordered_by_when_they_settled():
    """``Log SK`` is random, so the last row of an object is its latest attempt
    only when the rows are ordered by time first."""

    from weaver.catalogue.state import read_installed_catalogue

    connection = _estate_connection(
        loads=(_current(LOAD_STATUS, "Order", result="Failed"),)
    )

    read_installed_catalogue(connection, tables=HEALTH_TABLES, load_history=True)

    (statement,) = _log_statements(connection)
    assert statement.endswith(
        "ORDER BY [Workflow ID], [Schema name], [Object name], "
        "[Completed datetime], [Started datetime], [Log SK]"
    )


@weaver_test()
def test_a_mirrored_failure_is_not_looked_for_in_the_mirror():
    """Its runs are the source's, so the source catalogue is where they are."""

    from weaver.catalogue.state import read_installed_catalogue

    connection = _estate_connection(
        loads=(_current(LOAD_STATUS, "Order", result="Error"),),
        mirrored=("Order",),
    )

    read_installed_catalogue(connection, tables=HEALTH_TABLES, load_history=True)

    assert _log_statements(connection) == []


@weaver_test()
def test_a_source_catalogue_is_asked_for_the_target_its_mirror_names():
    """The source is read without ``_.Installation``; ``_.Mirror`` names the
    source target its runs were logged against."""

    from weaver.catalogue.state import read_installed_catalogue

    connection = _Batched(
        shape=(LOAD_STATUS, LOAD_STATISTIC, LOG),
        rows=[
            ("FROM [_].[LoadStatistic]", []),
            (
                "FROM [_].[LoadStatus]",
                [_current(LOAD_STATUS, "Customer", result="Error", item=REPORTING)],
            ),
        ],
    )

    read_installed_catalogue(
        connection,
        tables=SOURCE_TABLES,
        load_history=True,
        log_targets={
            ("warehouse", "reporting", "Tables/Sales", "Customer"): (
                "Warehouse",
                "Prod_WH",
            )
        },
    )

    (statement,) = _log_statements(connection)
    assert "[Target name] = N'Prod_WH'" in statement


@weaver_test()
def test_a_mirrored_estate_names_each_source_target_to_its_source_read(monkeypatch):
    import weaver.catalogue.state as state

    workspace = given_workspace(mirror="Warehouse/Weaver")
    asked = {}
    monkeypatch.setattr(
        state, "catalogue_for", lambda *_, **given: asked.update(given) or "source"
    )

    mirrored_source(
        _forked("Customer"),
        workspace=workspace,
        session=TestSession(workspace=workspace),
        operation="health",
        tables=SOURCE_TABLES,
        history=True,
    )

    item = WeaverItemId.parse(REPORTING)
    assert asked["log_targets"] == {
        (item.item_type.casefold(), item.item_name.casefold(), "Sales", "Customer"): (
            item.item_type,
            "Prod_WH",
        )
    }


@weaver_test()
def test_a_catalogue_without_a_log_reads_no_evidence():
    from weaver.catalogue.state import read_installed_catalogue

    connection = _Batched(
        shape=(LOAD_STATUS, LOAD_STATISTIC),
        rows=[("FROM [_].[LoadStatus]", [_current(LOAD_STATUS, "A", result="Error")])],
    )

    catalogue = read_installed_catalogue(
        connection, tables=(LOAD_STATUS,), load_history=True
    )

    assert catalogue.load_history.evidence == ()
    assert _log_statements(connection) == []


@weaver_test()
def test_a_report_starts_no_spark_session():
    """Health runs no authored code, so nothing crosses to Livy."""

    workspace = given_workspace()
    session = TestSession(workspace=workspace)

    report = run_health(
        session,
        workspace=workspace,
        as_of=NOW - timedelta(hours=24),
        generated_at=NOW,
        inventories=False,
    )

    assert report.status == "green"
    assert {call.kind for call in session.calls} == {"tsql"}


@weaver_test()
def test_the_declared_requirements_name_no_livy():
    from weaver_cli.main import _requires_health

    class _Args:
        targets = ("Lakehouse/Sales_LH", "Warehouse/Reporting_WH")

    assert "livy" not in _requires_health(_Args())
    assert "tds" in _requires_health(_Args())


# --- the catalogue an estate mirrors ------------------------------------------


def _forked(*mirrored: str) -> Catalogue:
    """A catalogue holding one item, with those objects recorded as mirrored."""

    item = WeaverItemId.parse(REPORTING)
    rows = {
        INSTALLATION.name: (installation_row(item, "Reporting_WH"),),
        MIRROR.name: tuple(
            {
                "item_type": item.item_type,
                "item_name": item.item_name,
                "schema_name": "Sales",
                "object_name": name,
                "source_workspace_name": "Prod",
                "source_target_name": "Prod_WH",
                "source_schema_name": "Sales",
                "source_object_name": name,
                "physical_type": "view",
            }
            for name in mirrored
        ),
    }
    return Catalogue(rows={item: rows})


@weaver_test()
def test_an_estate_that_mirrors_nothing_reads_no_second_catalogue():
    """One catalogue is the whole read, which is every estate that forks nothing."""

    workspace = given_workspace(mirror="Warehouse/Weaver")
    session = TestSession(workspace=workspace)

    source = mirrored_source(
        _forked(),
        workspace=workspace,
        session=session,
        operation="health",
        tables=SOURCE_TABLES,
    )

    assert source is None
    assert session.calls == []


@weaver_test()
def test_a_mirrored_estate_reads_the_catalogue_it_mirrors():
    """Live state for a mirrored object is recorded where its rows are written."""

    workspace = given_workspace(mirror="Warehouse/Weaver")
    session = TestSession(workspace=workspace)

    source = mirrored_source(
        _forked("Customer"),
        workspace=workspace,
        session=session,
        operation="health",
        tables=SOURCE_TABLES,
    )

    assert source is not None
    assert {str(call.detail["target"]) for call in session.calls} == {"Weaver"}


@weaver_test()
def test_a_mirrored_estate_with_no_configured_source_is_refused():
    """A copied ``_.LoadStatus`` row describes the fork's moment, not now."""

    workspace = given_workspace()
    session = TestSession(workspace=workspace)

    with pytest.raises(CommandError, match="mirror:"):
        mirrored_source(
            _forked("Customer"),
            workspace=workspace,
            session=session,
            operation="health",
            tables=SOURCE_TABLES,
        )

    assert session.calls == []


@weaver_test()
def test_a_source_catalogue_in_another_workspace_is_read_there():
    """A mirror may be made across workspaces; its source state stays where it is."""

    workspace = given_workspace(mirror="Prod/Warehouse/Weaver")
    session = TestSession(workspace=workspace)

    source = mirrored_source(
        _forked("Customer"),
        workspace=workspace,
        session=session,
        operation="health",
        tables=SOURCE_TABLES,
    )

    assert source is not None
    assert {(call.workspace, str(call.detail["target"])) for call in session.calls} == {
        ("Prod", "Weaver")
    }
