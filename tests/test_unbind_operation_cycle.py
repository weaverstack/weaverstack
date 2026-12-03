"""Unbind reads the catalogue and the workspace, and changes only the catalogue."""

from __future__ import annotations

import pytest
from support.sessions import given_session
from support.weaver_test import weaver_test
from support.workspaces import given_resolver, given_workspace
from test_unbind_cycle import _Catalogue

import weaver
from weaver.errors import CommandError
from weaver.store import FilesystemStore

ROWS = (
    {"item_type": "Lakehouse", "item_name": "Sales", "target_name": "Sales_Dev"},
    {
        "item_type": "SemanticModel",
        "item_name": "Reporting",
        "target_name": "Reporting_Dev",
    },
    {"item_type": "Report", "item_name": "Executive", "target_name": "Executive_Dev"},
)


def _runtime():
    from weaver.catalogue.tables import BOOKMARK, LOAD_STATISTIC, LOAD_STATUS, LOG

    def scoped(item):
        return {
            "item_type": "Lakehouse",
            "item_name": item,
            "schema_name": "dbo",
            "object_name": "Orders",
        }

    return {
        BOOKMARK: [scoped("Sales")],
        LOAD_STATUS: [scoped("Sales"), scoped("Other")],
        LOAD_STATISTIC: [{**scoped("Sales"), "load_statistic_sk": "1"}],
        LOG: [
            {"log_sk": str(n), "target_type": "Lakehouse", "target_name": "Sales_Dev"}
            for n in range(2)
        ],
    }


RUNTIME = _runtime()


@pytest.fixture
def estate(monkeypatch):
    """Sales_Dev still exists; Reporting_Dev was deleted from the workspace."""

    from weaver.catalogue import connection

    catalogue = _Catalogue(ROWS, RUNTIME)
    monkeypatch.setattr(connection, "catalogue_connection", lambda *_a, **_k: catalogue)
    workspace = given_workspace(catalogue="Warehouse/Weaver")
    session = given_session(
        workspace=workspace,
        store=FilesystemStore(),
        resolver=given_resolver(
            workspace=workspace, lakehouses=("Sales_Dev",), warehouses=("Weaver",)
        ),
    )
    return session


def plan(session, *targets, prune_log=False):
    return weaver.plan_unbind(
        targets,
        workspace="Demo",
        catalogue="Warehouse/Weaver",
        prune_log=prune_log,
        session=session,
    )


@weaver_test()
def test_plan_names_the_logical_items_and_whether_each_target_exists(estate):
    settled = plan(estate, "Lakehouse/Sales_Dev", "SemanticModel/Reporting_Dev")
    assert settled.still_in_fabric == ("Lakehouse/Sales_Dev",)
    lines = settled.describe().splitlines()
    assert lines[0] == "Unbind plan — Workspace Demo"
    assert "Lakehouse/Sales → Sales_Dev (still in Fabric)" in lines
    assert "SemanticModel/Reporting → Reporting_Dev (not in Fabric)" in lines
    # A preview before the question is not a dry run.
    assert "Nothing was changed." not in lines


@weaver_test()
def test_unbind_runs_only_the_claim_deletion(estate, monkeypatch):
    captured = []
    execute = estate.execute_mutation

    def record(mutation, payloads):
        captured.append(mutation)
        return execute(mutation, payloads)

    monkeypatch.setattr(estate, "execute_mutation", record)
    result = weaver.unbind(
        plan=plan(estate, "SemanticModel/Reporting_Dev"), session=estate
    )
    (mutation,) = captured
    assert [
        a.kind for s in mutation.sequences for b in s.batches for a in b.actions
    ] == ["unbind_catalogue_claims"]
    assert result.logical_items == ("SemanticModel/Reporting",)
    deletes = [s for s in estate.tsql if "DELETE" in s.upper()]
    assert deletes and all("Reporting" in s for s in deletes)
    assert not any("Sales" in s for s in deletes)


@weaver_test()
def test_a_report_claim_unbinds_like_any_other(estate):
    result = weaver.unbind(plan=plan(estate, "Report/Executive_Dev"), session=estate)

    assert result.logical_items == ("Report/Executive",)
    deletes = [s for s in estate.tsql if "DELETE" in s.upper()]
    assert deletes and all("Executive" in s for s in deletes)
    assert not any("Reporting" in s or "Sales" in s for s in deletes)


@weaver_test()
def test_dry_run_changes_nothing(estate):
    result = weaver.unbind(
        "SemanticModel/Reporting_Dev",
        workspace="Demo",
        catalogue="Warehouse/Weaver",
        dry_run=True,
        session=estate,
    )
    assert result.dry_run and not result.logical_items
    assert not any("DELETE" in s.upper() for s in estate.tsql)


@pytest.mark.parametrize(
    "targets,message",
    [
        ((), "at least one target"),
        (("Lakehouse/Unknown",), "records no item in Lakehouse/Unknown"),
        (("Warehouse/Weaver",), "is the catalogue"),
    ],
)
@weaver_test()
def test_refusals_precede_any_change(estate, targets, message):
    with pytest.raises(CommandError, match=message):
        plan(estate, *targets)
    assert not any("DELETE" in s.upper() for s in estate.tsql)


@pytest.mark.parametrize(
    "target,answer,unbound",
    [
        ("SemanticModel/Reporting_Dev", None, True),
        ("Lakehouse/Sales_Dev", None, False),
        ("Lakehouse/Sales_Dev", "--yes", True),
    ],
)
@weaver_test()
def test_cli_confirms_only_an_item_that_still_exists(
    estate, monkeypatch, capsys, target, answer, unbound
):
    import importlib
    from contextlib import nullcontext

    cli = importlib.import_module("weaver_cli.main")
    monkeypatch.setattr(cli, "_resolve_workspace", lambda _args: estate.workspace)
    monkeypatch.setattr(
        cli, "_running_session", lambda _args, _workspace: nullcontext(estate)
    )
    arguments = [
        "unbind",
        target,
        "--workspace",
        "Demo",
        "--catalogue",
        "Warehouse/Weaver",
        "--non-interactive",
    ]
    code = cli.main(arguments + ([answer] if answer else []))
    output = capsys.readouterr()
    assert (code == 0) is unbound
    assert any("DELETE" in s.upper() for s in estate.tsql) is unbound
    if not unbound:
        assert "Lakehouse/Sales_Dev is still in Fabric" in output.err + output.out


@weaver_test()
def test_the_plan_counts_the_runtime_rows_it_removes(estate):
    kept = plan(estate, "Lakehouse/Sales_Dev")
    assert dict(kept.runtime_rows) == {"Bookmark": 1, "LoadStatus": 1, "TestStatus": 0}
    described = kept.describe()
    assert "    1 load progress record, the next load starts from scratch" in described
    assert "    2 log entries, --prune-log removes them" in described

    pruned = plan(estate, "Lakehouse/Sales_Dev", prune_log=True)
    assert pruned.to_mapping()["prune_log"] is True
    assert pruned.to_mapping()["runtime_rows"] == {
        "Bookmark": 1,
        "LoadStatus": 1,
        "TestStatus": 0,
        "Log": 2,
        "LoadStatistic": 1,
    }
    assert "--prune-log removes them" not in pruned.describe()
    assert "  Drop, data lost\n    2 log entries" in pruned.describe()


@pytest.mark.parametrize("prune_log", [False, True])
@weaver_test()
def test_execution_prunes_history_only_when_the_plan_says_so(estate, prune_log):
    settled = plan(estate, "Lakehouse/Sales_Dev", prune_log=prune_log)
    weaver.unbind(plan=settled, session=estate)

    tables = {s.split("\n", 1)[0] for s in estate.tsql if "DELETE" in s.upper()}
    assert {
        "DELETE FROM [_].[Bookmark]",
        "DELETE FROM [_].[LoadStatus]",
        "DELETE FROM [_].[TestStatus]",
    } <= tables
    history = {"DELETE FROM [_].[Log]", "DELETE FROM [_].[LoadStatistic]"}
    assert (history & tables == history) is prune_log
    assert bool(history & tables) is prune_log


@weaver_test()
def test_prune_log_beside_a_settled_plan_is_refused(estate):
    settled = plan(estate, "Lakehouse/Sales_Dev")
    with pytest.raises(CommandError, match="settled plan or planning arguments"):
        weaver.unbind(plan=settled, prune_log=True, session=estate)


@weaver_test()
def test_cli_dry_run_lists_the_rows_it_would_remove(estate, monkeypatch, capsys):
    import importlib
    from contextlib import nullcontext

    cli = importlib.import_module("weaver_cli.main")
    monkeypatch.setattr(cli, "_resolve_workspace", lambda _args: estate.workspace)
    monkeypatch.setattr(
        cli, "_running_session", lambda _args, _workspace: nullcontext(estate)
    )
    code = cli.main(
        [
            "unbind",
            "Lakehouse/Sales_Dev",
            "--workspace",
            "Demo",
            "--catalogue",
            "Warehouse/Weaver",
            "--prune-log",
            "--dry-run",
            "--non-interactive",
        ]
    )
    output = capsys.readouterr().out
    assert code == 0
    assert output.startswith("Unbind plan (dry run) — Workspace Demo\n")
    assert "  Drop, data lost\n    2 log entries\n    1 load statistic\n" in output
    assert "    1 load progress record, the next load starts from scratch" in output
    assert output.rstrip().endswith("Nothing was changed.\n--json gives every action.")
    assert not any("DELETE" in s.upper() for s in estate.tsql)


@weaver_test()
def test_a_plan_that_keeps_history_counts_what_it_keeps(estate):
    """One counting query reads both, so the dry run can say what stays."""

    kept = plan(estate, "Lakehouse/Sales_Dev")
    assert dict(kept.history_rows) == {"Log": 2, "LoadStatistic": 1}
    pruned = plan(estate, "Lakehouse/Sales_Dev", prune_log=True)
    assert dict(pruned.history_rows) == {}


@weaver_test()
def test_cli_json_dry_run_is_the_plan_mapping(estate, monkeypatch, capsys):
    import importlib
    import json
    from contextlib import nullcontext

    cli = importlib.import_module("weaver_cli.main")
    monkeypatch.setattr(cli, "_resolve_workspace", lambda _args: estate.workspace)
    monkeypatch.setattr(
        cli, "_running_session", lambda _args, _workspace: nullcontext(estate)
    )
    arguments = ["unbind", "Lakehouse/Sales_Dev", "--workspace", "Demo"]
    arguments += ["--catalogue", "Warehouse/Weaver", "--dry-run", "--json"]

    assert cli.main(arguments) == 0

    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {
        "workspace",
        "catalogue",
        "targets",
        "prune_log",
        "runtime_rows",
    }
    assert payload["runtime_rows"] == {"Bookmark": 1, "LoadStatus": 1, "TestStatus": 0}


@pytest.mark.parametrize(
    "spellings",
    [
        ("Lakehouse/sales_dev",),
        ("Lakehouse/SALES_DEV",),
        ("Lakehouse/Sales_Dev", "Lakehouse/sales_dev"),
    ],
)
@weaver_test()
def test_a_target_is_named_as_the_catalogue_spells_it_and_once(estate, spellings):
    settled = plan(estate, *spellings)

    assert [str(target) for target in settled.targets] == ["Lakehouse/Sales_Dev"]
    assert [one["target"] for one in settled.to_mapping()["targets"]] == [
        "Lakehouse/Sales_Dev"
    ]
    assert settled.still_in_fabric == ("Lakehouse/Sales_Dev",)
    assert dict(settled.runtime_rows) == {
        "Bookmark": 1,
        "LoadStatus": 1,
        "TestStatus": 0,
    }

    result = weaver.unbind(plan=settled, session=estate)

    assert result.logical_items == ("Lakehouse/Sales",)
    deletes = [s for s in estate.tsql if "DELETE" in s.upper()]
    assert deletes and all("N'Sales'" in s for s in deletes if "Log" not in s)
