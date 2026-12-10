"""A test run from a client does not hold Warehouse validations for Spark.

Validations are independent, so a client runs those that need no Spark itself,
while Spark starts, records them, and sends only the Lakehouse ones to Fabric.
Fabric is a configured answer here; what it runs is the Fabric suite's.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from factories import (
    installed_catalogue,
    lakehouse_test,
    load_estate,
    load_estate_bindings,
)
from support.catalogues import Recording
from support.weaver_test import weaver_test
from support.workspaces import given_workspace

from weaver.catalogue.tables import TEST_STATUS
from weaver.declaration.model import WeaverItemId
from weaver.operations.test import run_source_test, run_test
from weaver.run import RunState
from weaver.sessions.program import FabricRun
from weaver.sessions.testing import TestSession
from weaver.test_report import FAILED, PASSED, ValidationNodeReport, ValidationRunReport

RAW = WeaverItemId.parse("Lakehouse/Raw")
REPORTING = WeaverItemId.parse("Warehouse/Reporting")
LAKEHOUSE_TEST = "Lakehouse/Raw/Sales.OrderHasRows"
WAREHOUSE_TEST = "Warehouse/Reporting/Sales.SummaryReconciles"

WAREHOUSE_TEST_TEXT = """\
/*
Test ID: Sales.SummaryReconciles

Description: The summary holds every order.

Primary key: OrderId
*/

select OrderId from [Sales].[Order];

select OrderId from [Sales].[Summary];
"""


class Client(TestSession):
    """A client that notes when it sends a run to Fabric."""

    def __init__(self, events, **options) -> None:
        super().__init__(**options)
        self.events = events
        self.prepared = []

    def prepare(self, required, *, workspace=None):
        self.prepared.append(tuple(required))
        self.events.append("prepare")

    def execute_run_in_fabric(self, run, *, workspace=None):
        self.events.append("send")
        return super().execute_run_in_fabric(run, workspace=workspace)


@pytest.fixture
def events():
    return []


@pytest.fixture
def estate(tmp_path, events):
    root = tmp_path / "repository"
    load_estate(root)
    (root / "Lakehouse/Raw/tests").mkdir(parents=True)
    (root / "Lakehouse/Raw/tests/Sales__OrderHasRows.py").write_text(
        lakehouse_test("Sales.OrderHasRows", primary_key="OrderId"), encoding="utf-8"
    )
    (root / "Warehouse/Reporting/tests").mkdir(parents=True)
    (root / "Warehouse/Reporting/tests/Sales.SummaryReconciles.sql").write_text(
        WAREHOUSE_TEST_TEXT, encoding="utf-8"
    )
    from weaver.declaration import parse_item_repository
    from weaver.locations import Location

    repository = parse_item_repository(Location(str(root)))
    catalogue = installed_catalogue(repository, load_estate_bindings())
    writer = Recording()
    original = writer.flush

    def flush():
        events.append("record")
        original()

    writer.flush = flush
    catalogue._writer = writer
    return root, catalogue, writer


@pytest.fixture
def dispatched(monkeypatch, events):
    from weaver.runtime.validation_result import TestResult

    def dispatch(node, **policy):
        events.append(f"run {node.node_id}")
        return TestResult()

    monkeypatch.setattr("weaver.run.dispatch_primitive", dispatch)


def _fabric_report(status=FAILED) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    return ValidationRunReport(
        status=status,
        nodes=(
            ValidationNodeReport(
                logical_id=LAKEHOUSE_TEST,
                kind="Test",
                physical_target="Lakehouse/Raw_LH",
                primitive_kind="python_validation",
                dispatch_location="",
                status=status,
                executed=True,
            ),
        ),
        workflow_id="sent",
        started_at=now,
        finished_at=now,
    ).to_mapping()


def _workspace():
    return given_workspace(catalogue="Warehouse/Weaver_LH", environment="weaver")


@weaver_test()
def test_warehouse_validations_run_and_record_before_spark_work_is_sent(
    estate, dispatched, events
):
    _, catalogue, writer = estate
    workspace = _workspace()
    session = Client(events, workspace=workspace)
    session.answer_python(_fabric_report())

    report = run_test(
        session,
        workspace=workspace,
        items=(RAW, REPORTING),
        state=RunState(catalogue=catalogue),
    )

    assert events == ["prepare", f"run {WAREHOUSE_TEST}", "record", "send"]
    assert session.prepared == [("livy",)]
    (sent,) = [call.body for call in session.calls if call.kind == "run"]
    assert sent["arguments"]["request"]["selected"] == [LAKEHOUSE_TEST]
    assert [row["object_name"] for _, row in writer.updated] == ["SummaryReconciles"]
    assert {table for table, _ in writer.updated} == {TEST_STATUS.name}
    assert {node.logical_id: node.status for node in report.nodes} == {
        LAKEHOUSE_TEST: FAILED,
        WAREHOUSE_TEST: PASSED,
    }
    assert report.status == FAILED
    assert report.workflow_id == writer.updated[0][1]["workflow_id"]


@weaver_test()
def test_a_run_with_only_spark_validations_is_sent_whole(estate, dispatched, events):
    _, catalogue, writer = estate
    workspace = _workspace()
    session = Client(events, workspace=workspace)
    session.answer_python(_fabric_report(PASSED))

    report = run_test(
        session,
        workspace=workspace,
        items=(RAW,),
        state=RunState(catalogue=catalogue),
    )

    assert events == ["send"]
    (sent,) = [call.body for call in session.calls if call.kind == "run"]
    assert sent["arguments"]["request"]["selected"] is None
    assert writer.updated == []
    assert report.workflow_id == "sent"


@weaver_test()
def test_in_fabric_a_mixed_run_is_not_divided(estate, dispatched, events):
    _, catalogue, writer = estate
    workspace = _workspace()
    session = Client(events, workspace=workspace, executes_here=True)

    report = run_test(
        session,
        workspace=workspace,
        items=(RAW, REPORTING),
        state=RunState(catalogue=catalogue),
    )

    assert "send" not in events and "prepare" not in events
    assert {node.logical_id for node in report.nodes} == {
        LAKEHOUSE_TEST,
        WAREHOUSE_TEST,
    }


@weaver_test()
def test_source_warehouse_validations_run_before_spark_work_is_sent(
    estate, monkeypatch, events
):
    from weaver.operations.project import Project
    from weaver.test_report import PASSED as SOURCE_PASSED

    root, _, _ = estate
    workspace = _workspace()
    session = Client(events, workspace=workspace)
    session.answer_python(_fabric_report(PASSED))

    def source_nodes(session, *, validations, **policy):
        events.append("run " + ", ".join(str(each.logical) for each in validations))
        return tuple(
            ValidationNodeReport(
                logical_id=str(each.logical),
                kind="Test",
                physical_target="",
                primitive_kind="warehouse_procedure",
                dispatch_location="",
                status=SOURCE_PASSED,
            )
            for each in validations
        )

    monkeypatch.setattr("weaver.test_file.source_validation_nodes", source_nodes)

    report = run_source_test(
        session,
        workspace=workspace,
        project=Project(str(root), workspace),
        items=(RAW, REPORTING),
    )

    assert events == ["prepare", f"run {WAREHOUSE_TEST}", "send"]
    (sent,) = [call.body for call in session.calls if call.kind == "run"]
    assert [each["item"] for each in sent["arguments"]["validations"]] == [str(RAW)]
    assert [node.logical_id for node in report.nodes] == [
        LAKEHOUSE_TEST,
        WAREHOUSE_TEST,
    ]


class InProcessFabric(Client):
    """A client whose Fabric runs the sent entry here, in the Fabric position.

    So the request a client sends is planned again by the real entry, and what
    Fabric dispatches is what that plan selects.
    """

    def execute_run_in_fabric(self, run, *, workspace=None):
        self.events.append("send")
        fabric = TestSession(workspace=workspace, executes_here=True)
        carried = run.entry(session=fabric, workspace=workspace, **run.arguments())
        return run.decode(carried)


@weaver_test()
def test_fabric_plans_only_the_spark_validations_it_is_sent(estate, dispatched, events):
    _, catalogue, _ = estate
    workspace = _workspace()
    session = InProcessFabric(events, workspace=workspace)

    report = run_test(
        session,
        workspace=workspace,
        items=(RAW, REPORTING),
        # A pattern matching validations on both sides of the divide.
        names=("Sales\\..*",),
        state=RunState(catalogue=catalogue),
    )

    assert events == [
        "prepare",
        f"run {WAREHOUSE_TEST}",
        "record",
        "send",
        f"run {LAKEHOUSE_TEST}",
    ]
    assert {node.logical_id: node.status for node in report.nodes} == {
        LAKEHOUSE_TEST: PASSED,
        WAREHOUSE_TEST: PASSED,
    }


@weaver_test()
def test_a_divided_run_reports_in_the_order_an_undivided_run_does(
    estate, dispatched, events
):
    _, catalogue, _ = estate
    workspace = _workspace()

    def ran(session):
        return run_test(
            session,
            workspace=workspace,
            items=(RAW, REPORTING),
            state=RunState(catalogue=catalogue),
        )

    divided = ran(InProcessFabric(events, workspace=workspace))
    whole = ran(Client([], workspace=workspace, executes_here=True))

    assert [node.key for node in divided.nodes] == [node.key for node in whole.nodes]


@weaver_test()
def test_a_dry_run_on_a_mixed_estate_is_not_divided(estate, dispatched, events):
    _, catalogue, _ = estate
    workspace = _workspace()
    session = Client(events, workspace=workspace)

    report = run_test(
        session,
        workspace=workspace,
        items=(RAW, REPORTING),
        state=RunState(catalogue=catalogue),
        dry_run=True,
    )

    assert events == []
    assert session.calls == []
    assert {node.logical_id for node in report.nodes} == {
        LAKEHOUSE_TEST,
        WAREHOUSE_TEST,
    }


@weaver_test()
def test_a_run_across_catalogues_divides_and_records_each_part_where_it_lives(
    estate, dispatched, events, monkeypatch
):
    import weaver
    import weaver.operations.joined as joined
    import weaver.run.state as run_state
    from weaver.declaration import parse_item_repository
    from weaver.locations import Location

    root, _, _ = estate
    repository = parse_item_repository(Location(str(root)))
    writers = {"Sales": Recording(), "Finance": Recording()}

    def read(*, session, workspace, tables=None):
        held = installed_catalogue(repository, load_estate_bindings())
        held._writer = writers[workspace.workspace]
        return held

    monkeypatch.setattr(run_state, "read_installed_catalogue", read)
    monkeypatch.setattr(joined, "retried", lambda work, **asked: work())
    session = InProcessFabric(
        events,
        workspace=given_workspace(
            workspace="Sales", catalogue="Warehouse/Weaver", environment="weaver"
        ),
    )

    report = weaver.test(
        ["Sales", "Finance"],
        catalogue=["Sales/Warehouse/Weaver", "Finance/Warehouse/Weaver"],
        session=session,
    )

    here = [
        event for event in events[: events.index("send")] if event.startswith("run")
    ]
    there = [
        event for event in events[events.index("send") :] if event.startswith("run")
    ]
    assert sorted(here) == [
        f"run Finance::{WAREHOUSE_TEST}",
        f"run Sales::{WAREHOUSE_TEST}",
    ]
    assert sorted(there) == [
        f"run Finance::{LAKEHOUSE_TEST}",
        f"run Sales::{LAKEHOUSE_TEST}",
    ]
    assert session.prepared == [("livy",)]
    assert {node.key for node in report.nodes} == {
        f"{label}::{test}"
        for label in ("Sales", "Finance")
        for test in (LAKEHOUSE_TEST, WAREHOUSE_TEST)
    }
    # Each catalogue records its own client part; Fabric records the rest
    # through the catalogue it is sent.
    for writer in writers.values():
        assert [row["object_name"] for _, row in writer.updated] == [
            "SummaryReconciles"
        ]


# --- what is Spark's ----------------------------------------------------------


def _node(kind, *, expected=None):
    from types import SimpleNamespace

    from weaver.run.graph import RunNode

    return RunNode(
        node_id="n",
        physical_target=None,
        primitive_kind=kind,
        installed=SimpleNamespace(expected_target=expected),
    )


@weaver_test()
def test_a_dax_test_reading_a_lakehouse_goes_with_the_spark_part():
    from weaver.operations.test import _reads_spark
    from weaver.run.resolution import (
        PYTHON_VALIDATION,
        SEMANTIC_VALIDATION,
        WAREHOUSE_PROCEDURE,
    )
    from weaver.targets import PhysicalTargetRef

    lakehouse = PhysicalTargetRef(kind="lakehouse", name="Raw_LH")
    warehouse = PhysicalTargetRef(kind="warehouse", name="Reporting_WH")

    assert _reads_spark(_node(PYTHON_VALIDATION))
    assert _reads_spark(_node(SEMANTIC_VALIDATION, expected=lakehouse))
    assert not _reads_spark(_node(SEMANTIC_VALIDATION, expected=warehouse))
    assert not _reads_spark(_node(SEMANTIC_VALIDATION))
    assert not _reads_spark(_node(WAREHOUSE_PROCEDURE))


@weaver_test()
def test_a_source_dax_test_reading_a_lakehouse_goes_with_the_spark_part():
    from types import SimpleNamespace

    from weaver.operations.test import _source_reads_spark

    workspace = _workspace()

    def validation(item, expected=None):
        return SimpleNamespace(
            item=WeaverItemId.parse(item),
            source=SimpleNamespace(document=SimpleNamespace(expected_source=expected)),
        )

    model = "SemanticModel/Sales"
    assert _source_reads_spark(workspace, validation("Lakehouse/Raw"))
    assert _source_reads_spark(workspace, validation(model, "Lakehouse/Raw"))
    assert not _source_reads_spark(workspace, validation(model, "Warehouse/Reporting"))
    assert not _source_reads_spark(workspace, validation(model))
    assert not _source_reads_spark(workspace, validation("Warehouse/Reporting"))


# --- how a Session runs a divided run -------------------------------------------


def _divided(session, *, records_catalogue=True):
    def part(name, needs_spark):
        return FabricRun(
            name="test",
            needs_spark=needs_spark,
            call=lambda here: {"part": name, "workflow": here.workflow_id},
            entry=lambda **_: {},
            arguments=lambda: {"part": name},
            decode=lambda carried: {**carried, "workflow": session.workflow_id},
            records_catalogue=records_catalogue,
        )

    return FabricRun(
        name="test",
        needs_spark=True,
        call=lambda here: "whole",
        entry=lambda **_: {},
        arguments=dict,
        decode=dict,
        records_catalogue=records_catalogue,
        divide=lambda: (part("here", False), part("there", True)),
        combine=lambda here, there: (here, there),
    )


@weaver_test()
def test_a_divided_run_records_both_parts_under_one_workflow():
    session = TestSession(workspace=_workspace())
    session.answer_python({"part": "there"})

    here, there = session.execute_run(_divided(session))

    assert here["part"] == "here" and there["part"] == "there"
    assert here["workflow"] is not None
    assert here["workflow"] == there["workflow"]
    assert session.workflow_id is None


@weaver_test()
def test_a_divided_run_inside_a_workflow_records_under_it_and_leaves_it_open():
    session = TestSession(workspace=_workspace())
    session.answer_python({"part": "there"})

    with session.workflow("outer"):
        here, there = session.execute_run(_divided(session))
        assert session.workflow_id == "outer"

    assert here["workflow"] == there["workflow"] == "outer"
    assert session.workflow_id is None


@weaver_test()
def test_a_run_that_records_nothing_opens_no_workflow():
    session = TestSession(workspace=_workspace())
    session.answer_python({"part": "there"})

    here, there = session.execute_run(_divided(session, records_catalogue=False))

    assert here["workflow"] is None and there["workflow"] is None


@weaver_test()
def test_spark_failing_to_start_ahead_still_runs_both_parts():
    class Refusing(TestSession):
        def prepare(self, required, *, workspace=None):
            raise RuntimeError("no Spark yet")

    session = Refusing(workspace=_workspace())
    session.answer_python({"part": "there"})

    here, there = session.execute_run(_divided(session))

    assert here["part"] == "here" and there["part"] == "there"


@weaver_test()
def test_a_run_that_divides_must_say_how_to_combine():
    with pytest.raises(ValueError, match="needs combine"):
        FabricRun(
            name="test",
            needs_spark=True,
            call=lambda here: None,
            entry=lambda **_: {},
            arguments=dict,
            decode=dict,
            divide=lambda: None,
        )
