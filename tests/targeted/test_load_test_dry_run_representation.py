"""What ``weaver load --dry-run`` and ``weaver test --dry-run`` say.

Both read in the shared dry-run frame: each item as ``Logical → physical``,
what it loads or runs under a plain consequence, the order loads wait in, and
what the plan leaves out. Endpoint
refreshes are waits between loads, not work, so they appear only as a note.

The load plans come from the real planner over the estates the load cycle and
stale-selection modules build, so the text is what a person would read.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace

import pytest
import test_file_test_workspace_boundary as file_tests
import test_load_dry_run_cycle as load_cycle
import test_load_stale_selection_boundary as stale_selection
from support.weaver_test import weaver_test

import weaver
from weaver.load_report import VALIDATED, LoadNodeReport, LoadRunReport
from weaver_cli.main import main

# The estates and Sessions those modules prepare, as fixtures here.
session = load_cycle.session
prepared = stale_selection.prepared
routing = file_tests.routing
source_selection = file_tests.source_selection

PLAIN = """\
Load plan (dry run) — Workspace Demo

Lakehouse/Raw → Raw_LH
  Load
    1 folder
      Sales.Export
    2 tables
      Sales.Order
      Sales.Daily (after Sales.Order)

Warehouse/Reporting → Reporting_WH
  Load
    1 table
      Sales.Summary (after Lakehouse/Raw)

Totals
  Load      4

Warehouse/Reporting waits for the SQL endpoint of Raw_LH to refresh.

Run weaver load without --dry-run to apply this plan.
Nothing was changed.
--json gives every action."""


def assert_plain_words(text: str) -> None:
    """No planner vocabulary, physical areas or shouted keywords."""

    for internal in ("load:", "refresh:", "publish:", "Tables/", "Files/"):
        assert internal not in text
    for word in ("validated", "planned", "succeeded"):
        assert word not in text.casefold().split()
    # Names are listed six spaces in, and an object's name is the author's.
    words = "\n".join(
        line for line in text.splitlines() if not line.startswith(" " * 6)
    )
    assert not re.search(r"\b(?!SQL\b)[A-Z]{3,}\b", words)


# --- load ---------------------------------------------------------------------


@weaver_test()
def test_a_load_plan_says_what_each_item_loads_and_in_what_order(session):
    text = load_cycle.dry_run(session).summary()

    assert text == PLAIN
    assert_plain_words(text)


@weaver_test()
def test_a_reload_plan_lists_each_table_once_as_emptied_and_reloaded(session):
    report = load_cycle.dry_run(
        session, names=("Tables/Sales.Order", "Sales.Summary"), reload=True
    )
    text = report.summary()

    assert str(report) == text
    assert (
        "Lakehouse/Raw → Raw_LH\n"
        "  Drop, data lost\n"
        "    1 table, emptied and reloaded from the start\n"
        "      Sales.Order\n"
        "\n"
    ) in text
    assert (
        "Warehouse/Reporting → Reporting_WH\n"
        "  Drop, data lost\n"
        "    1 table, emptied and reloaded from the start\n"
        "      Sales.Summary (after Lakehouse/Raw)\n"
    ) in text
    assert "Load\n" not in text and text.count("Sales.Order") == 1
    assert (
        "--reload empties every selected table and resets its load progress, "
        "so each loads again from the start of its source. The rows there now "
        "are lost."
    ) in text
    assert "\nTotals\n  Drop, data lost      2\n\n" in text
    assert "Run weaver load --reload without --dry-run to apply this plan." in text
    assert_plain_words(text)


@weaver_test()
def test_a_named_plan_says_how_much_it_leaves_out(session):
    text = load_cycle.dry_run(
        session, load_cycle.REPORTING, names=("Sales.Summary",)
    ).summary()

    assert "Warehouse/Reporting → Reporting_WH" in text
    assert "Lakehouse/Raw" not in text
    assert "\nNothing to load." not in text
    # Only the requested item's loadables count as left out.
    assert "objects left out" not in text

    text = load_cycle.dry_run(session, names=("Sales.Summary",)).summary()

    assert "3 objects left out (not selected)." in text


@weaver_test()
def test_a_stale_plan_says_what_it_leaves_out_as_up_to_date(prepared):
    report = stale_selection.dry_run(
        prepared,
        stale_selection.mixed_estate().catalogue(),
        items=(stale_selection.RAW_ITEM,),
        stale=True,
        as_of=stale_selection.YESTERDAY,
    )
    text = report.summary()

    assert (
        "Lakehouse/Raw → Raw_LH\n"
        "  Load\n"
        "    3 tables\n"
        "      Ref.Region\n"
        "      Sales.Overdue\n"
        "      Sales.Rebuilt\n"
    ) in text
    assert "2 objects left out (up to date)." in text
    assert sorted(report.left_out) == [
        "Lakehouse/Raw/Tables/Ref.Country",
        "Lakehouse/Raw/Tables/Sales.Fresh",
    ]


def _node(logical_id: str, *, kind: str = "warehouse_procedure", **values):
    item, _, name = logical_id.rpartition("/")
    target = {"Warehouse/Sales": "Warehouse/Sales_WH"}.get(item, item)
    return LoadNodeReport(
        node_id=f"load:{target}/{name}",
        logical_id=logical_id,
        physical_target=target,
        primitive_kind=kind,
        dispatch_location=None,
        status=VALIDATED,
        **values,
    )


@weaver_test()
def test_a_semantic_model_is_refreshed_after_what_it_reads():
    loads = [_node(f"Warehouse/Sales/Sales.T{i}") for i in range(5)]
    model = replace(
        _node("SemanticModel/Sales", kind="semantic_refresh"),
        node_id="load:SemanticModel/Sales",
        physical_target="SemanticModel/Sales",
    )
    report = LoadRunReport(
        requested=("Warehouse/Sales", "SemanticModel/Sales"),
        status="succeeded",
        dry_run=True,
        fault_tolerant=False,
        nodes=(*loads, model),
        edges=tuple((load.node_id, model.node_id) for load in loads),
        workspace="Demo",
    )
    text = report.summary()

    assert ("Warehouse/Sales → Sales_WH\n  Load\n    5 tables\n") in text
    assert (
        "SemanticModel/Sales → Sales\n"
        "  Refresh\n"
        "    1 semantic model, Power BI reloads its data, after Warehouse/Sales\n"
    ) in text
    assert "  Load         5\n  Refresh      1" in text
    assert_plain_words(text)


@weaver_test()
def test_a_load_waits_for_at_most_a_few_names_and_then_a_count():
    loads = [_node(f"Warehouse/Sales/Sales.T{i}") for i in range(5)]
    last = _node("Warehouse/Sales/Sales.Total")
    report = LoadRunReport(
        requested=("Warehouse/Sales",),
        status="succeeded",
        dry_run=True,
        fault_tolerant=False,
        nodes=(*loads, last),
        edges=tuple((load.node_id, last.node_id) for load in loads),
    )

    assert (
        "      Sales.Total (after Sales.T0, Sales.T1, Sales.T2 and 2 more)"
        in report.summary()
    )


def _plan(*nodes, edges=(), **values):
    return LoadRunReport(
        requested=tuple(dict.fromkeys(n.logical_id.rpartition("/")[0] for n in nodes)),
        status=values.pop("status", "succeeded"),
        dry_run=True,
        fault_tolerant=False,
        nodes=nodes,
        edges=tuple(edges),
        order=tuple(node.node_id for node in nodes),
        workspace="Demo",
        **values,
    )


@weaver_test()
def test_a_cycle_waits_forwards_only_and_is_named_in_plain_words():
    """``Sales.A`` loads first, so it waits for nothing; ``Sales.B`` waits for it."""

    first, second = _node("Warehouse/Sales/Sales.A"), _node("Warehouse/Sales/Sales.B")
    text = _plan(
        first,
        second,
        edges=((first.node_id, second.node_id), (second.node_id, first.node_id)),
    ).summary()

    assert "      Sales.A\n      Sales.B (after Sales.A)\n" in text
    assert "Sales.A (after" not in text
    assert (
        "Sales.A and Sales.B read one another, so each loads once and Sales.A "
        "reads what Sales.B loaded before."
    ) in text
    assert_plain_words(text)


@weaver_test()
def test_several_publication_waits_on_one_warehouse_are_one_note():
    from weaver.load_plan import ONELAKE_PUBLICATION

    tables = [_node(f"Warehouse/Sales/Sales.T{i}") for i in range(3)]
    waits = [
        replace(
            _node(f"Warehouse/Sales/Sales.T{i}", kind=ONELAKE_PUBLICATION),
            node_id=f"publish:Warehouse/Sales_WH/Sales.T{i}",
        )
        for i in range(3)
    ]
    reader = _node("Lakehouse/Analysis/DWG.Summary")
    edges = [(t.node_id, w.node_id) for t, w in zip(tables, waits)]
    edges += [(w.node_id, reader.node_id) for w in waits]
    text = _plan(*tables, *waits, reader, edges=edges).summary()

    note = "Lakehouse/Analysis waits for Sales_WH's tables to reach OneLake."
    assert text.count(note) == 1
    assert "DWG.Summary (after Warehouse/Sales)" in text


@weaver_test()
def test_a_joined_plan_names_each_wait_by_its_catalogue():
    from weaver.load_plan import ENDPOINT_REFRESH

    load = replace(_node("Lakehouse/Raw/Sales.Order"), catalogue="Core")
    refresh = replace(
        _node("Lakehouse/Raw/Sales.Order", kind=ENDPOINT_REFRESH),
        node_id="refresh:Lakehouse/Raw",
        catalogue="Core",
    )
    reader = replace(_node("Warehouse/Sales/Sales.Summary"), catalogue="Retail")
    text = _plan(
        load,
        refresh,
        reader,
        edges=((load.node_id, refresh.node_id), (refresh.node_id, reader.node_id)),
        catalogues=("Core", "Retail"),
    ).summary()

    assert (
        "Retail: Warehouse/Sales waits for the SQL endpoint of Core: Raw to refresh."
    ) in text
    assert "Sales.Summary (after Core: Lakehouse/Raw)" in text


@weaver_test()
def test_an_invalid_node_is_a_warning_and_the_plan_offers_no_next_step():
    from weaver.load_report import INVALID
    from weaver.run.result import error

    broken = replace(
        _node("Warehouse/Sales/Sales.Broken"),
        status=INVALID,
        messages=(error("unresolved", "Warehouse/Sales_WH is not installed."),),
    )
    text = _plan(broken, status="failed").summary()

    assert "Sales.Broken: Warehouse/Sales_WH is not installed." in text
    assert "  Load\n" not in text and "Totals" not in text
    assert "Sales_WH\n" not in text and "\nNothing to load.\n" in text
    assert "without --dry-run" not in text


@weaver_test()
def test_an_executed_load_never_reads_as_a_plan():
    executed = replace(_plan(_node("Warehouse/Sales/Sales.A")), dry_run=False)
    for text in (str(executed), executed.summary()):
        assert text == repr(executed)
        assert "dry run" not in text and "Nothing was changed." not in text


@weaver_test()
def test_a_plan_with_nothing_to_load_says_so():
    report = LoadRunReport(
        requested=("Lakehouse/Raw",),
        status="succeeded",
        dry_run=True,
        fault_tolerant=False,
        workspace="Demo",
        left_out=("Lakehouse/Raw/Tables/Sales.Order",),
        left_out_reason="up to date",
    )

    assert report.summary() == (
        "Load plan (dry run) — Workspace Demo\n"
        "\n"
        "Nothing to load.\n"
        "\n"
        "1 object left out (up to date).\n"
        "\n"
        "Nothing was changed.\n"
        "--json gives every action."
    )


@weaver_test()
def test_load_json_is_unchanged(session):
    report = load_cycle.dry_run(session)
    nodes = {node["logical_id"]: node for node in report.to_mapping()["nodes"]}

    assert set(nodes[None]) == {
        "node_id",
        "logical_id",
        "physical_target",
        "primitive_kind",
        "dispatch_location",
        "status",
        "executed",
        "started_at",
        "finished_at",
        "rows",
        "messages",
    }
    assert "left_out" not in report.to_mapping()
    assert LoadRunReport.from_mapping(report.to_mapping()).nodes == report.nodes


@weaver_test()
def test_the_cli_prints_the_load_plan(session, monkeypatch, desktop_credential, capsys):
    report = load_cycle.dry_run(session)
    monkeypatch.setattr(weaver, "load", lambda items, **kwargs: report)

    code = main(["load", "Lakehouse/Raw", "--workspace", "Demo", "--dry-run"])

    assert code == 0
    assert capsys.readouterr().out == report.summary() + "\n"

    main(["load", "Lakehouse/Raw", "--workspace", "Demo", "--dry-run", "--json"])

    assert json.loads(capsys.readouterr().out) == report.to_mapping()


# --- test ---------------------------------------------------------------------


ASSUMPTION = '''\
"""
Assumption ID: DWG.NoOrphans
Description: Every order has a customer.
"""
from weaver import Assumption

class DWG__NoOrphans(Assumption):
    def read(self):
        return None
'''


def _installed_test_plan(tmp_path):
    from factories import (
        ITEM,
        installed_catalogue,
        item_bindings,
        lakehouse_table,
        lakehouse_test,
        single_document_repository,
    )

    from weaver.declaration.model import WeaverItemId
    from weaver.operations.test import run_test
    from weaver.run import RunState
    from weaver.sessions.testing import TestSession
    from weaver.workspaces import Workspace

    repository = single_document_repository(
        tmp_path / "estate",
        documents={
            "Tables/DWG__Customer.py": lakehouse_table("DWG.Customer"),
            "tests/DWG__CustomerReconcile.py": lakehouse_test("DWG.CustomerReconcile"),
            "assumptions/DWG__NoOrphans.py": ASSUMPTION,
        },
    )
    state = RunState(
        catalogue=installed_catalogue(repository, item_bindings((ITEM, "Sales_LH")))
    )
    workspace = Workspace(workspace="Analytics", catalogue="Warehouse/Weaver")
    with TestSession(workspace=workspace) as opened:
        return run_test(
            opened,
            workspace=workspace,
            state=state,
            items=(WeaverItemId.parse(ITEM),),
            dry_run=True,
        )


@weaver_test()
def test_a_test_plan_says_which_validations_each_item_runs(tmp_path):
    report = _installed_test_plan(tmp_path)
    text = report.summary()

    assert text == (
        "Test plan (dry run) — Workspace Analytics\n"
        "\n"
        "Lakehouse/Sales → Sales_LH\n"
        "  Run\n"
        "    1 test\n"
        "      DWG.CustomerReconcile\n"
        "    1 assumption\n"
        "      DWG.NoOrphans\n"
        "\n"
        "Totals\n"
        "  Run      2\n"
        "\n"
        "Run weaver test without --dry-run to run these validations.\n"
        "Nothing was changed.\n"
        "--json gives every action."
    )
    assert str(report) == text
    assert "dry_run" not in report.to_mapping()
    assert_plain_words(text)


@weaver_test()
@pytest.mark.parametrize("kind", ["Test", "Assumption"])
def test_a_file_test_plan_uses_the_same_frame(routing, source_selection, kind):
    with file_tests._session() as opened:
        report = weaver.test(
            session=opened, dry_run=True, **source_selection("external", kind)
        )
    text = report.summary()
    name = "Sales.Match" if kind == "Test" else "Sales.NoViolations"

    assert text.startswith("Test plan (dry run) — Workspace Requested\n")
    assert (
        "Warehouse/Reporting → Reporting_WH\n"
        "  Run\n"
        f"    1 {kind.casefold()}\n"
        f"      {name}\n"
    ) in text
    assert_plain_words(text)


@weaver_test()
def test_the_cli_prints_the_test_plan(
    tmp_path, monkeypatch, desktop_credential, capsys
):
    report = _installed_test_plan(tmp_path)
    monkeypatch.setattr(weaver, "test", lambda items, **kwargs: report)

    code = main(["test", "Lakehouse/Sales", "--workspace", "Demo", "--dry-run"])

    assert code == 0
    assert capsys.readouterr().out == report.summary() + "\n"


@weaver_test()
def test_an_executed_test_run_never_reads_as_a_plan():
    from weaver.test_report import ValidationRunReport

    executed = ValidationRunReport(status="succeeded")
    for text in (str(executed), executed.summary()):
        assert text == repr(executed)
        assert "dry run" not in text and "Nothing was changed." not in text
    planned = replace(executed, dry_run=True, workspace="Demo")
    assert str(planned) == planned.summary()
    assert planned.summary().startswith("Test plan (dry run) — Workspace Demo")
