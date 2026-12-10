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


@weaver_test()
def test_a_divided_run_records_both_parts_under_one_workflow():
    session = TestSession(workspace=_workspace())
    session.answer_python({"part": "there"})
    seen = []

    def part(name, needs_spark):
        def call(here):
            seen.append((name, here.workflow_id))
            return {"part": name, "workflow": here.workflow_id}

        return FabricRun(
            name="test",
            needs_spark=needs_spark,
            call=call,
            entry=lambda **_: {},
            arguments=lambda: {"part": name},
            decode=lambda carried: {**carried, "workflow": session.workflow_id},
        )

    whole = FabricRun(
        name="test",
        needs_spark=True,
        call=lambda here: "whole",
        entry=lambda **_: {},
        arguments=dict,
        decode=dict,
        divide=lambda: (part("here", False), part("there", True)),
        combine=lambda here, there: (here, there),
    )

    here, there = session.execute_run(whole)

    assert here["part"] == "here" and there["part"] == "there"
    assert here["workflow"] is not None
    assert here["workflow"] == there["workflow"]
    assert session.workflow_id is None
