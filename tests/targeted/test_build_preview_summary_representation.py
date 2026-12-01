"""The dry-run summary states what a Build changes physically and what it loses.

Classification is a core function over the preview mapping, and the text is the
shared dry-run frame; the CLI only prints ``BuildPreview.summary()``.
"""

import importlib
import re
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from factories import full_estate
from support.weaver_test import weaver_test
from test_build_fixed_point_cycle import _bindings, _inventories, installed_catalogue
from test_build_preview_representation import preview
from test_procedure_prune_install import (
    HAND_WRITTEN,
    OLD_PROCEDURES,
    _after,
    _before,
    _plan,
)

from weaver.build_bundle.preview import physical_summary, plan_frame
from weaver.catalogue.state import Catalogue
from weaver.declaration import parse_item_repository
from weaver.dry_run import NAME_LIMIT, render_plan
from weaver.locations import Location
from weaver_cli.main import build_parser

LAKEHOUSE = "Lakehouse-Sales--lakehouse-Sales_LH"
WAREHOUSE = "Warehouse-Reporting--warehouse-Reporting_WH"


def groups(summary, target):
    item = next(i for i in summary["items"] if i["target"] == target)
    return {
        (g["category"], g["object_kind"], g["detail"]): g["names"]
        for g in item["groups"]
    }


def edited(tmp_path):
    repository = full_estate(tmp_path / "repo")
    catalogue = installed_catalogue(repository)
    rows = {item: dict(tables) for item, tables in catalogue.rows.items()}
    for tables in rows.values():
        tables["Registry"] = tuple(
            dict(row, signature="previous") for row in tables["Registry"]
        )
    return preview(repository, tmp_path / "plan", Catalogue(rows))


@weaver_test()
def test_rebuilt_tables_and_folders_lose_data_and_replaced_views_update(tmp_path):
    summary = physical_summary(edited(tmp_path).to_mapping())
    sales = groups(summary, "Sales_LH")
    assert sales[("dropped_data", "table", "rebuilt")] == [
        "DWG.Customer",
        "DWG.Summary",
    ]
    # Weaver regenerates its runtime load code; only the authored folder loses data.
    assert sales[("dropped_data", "folder", "rebuilt")] == ["Raw.CustomerCsv"]
    assert sales[("updated", "folder", None)] == ["_.Load"]
    assert sales[("updated", "view", None)] == ["DWG.ActiveCustomer"]
    assert "_.Bookmark" in sales[("updated", "runtime_reference", None)]
    reporting = groups(summary, "Reporting_WH")
    assert reporting[("dropped_data", "table", "rebuilt")] == ["Sales.Customer"]
    assert "Sales.Live" in reporting[("updated", "view", None)]
    assert reporting[("updated", "stored_procedure", None)]
    # A dropped and recreated object is one entry, never also a create.
    assert summary["counts"]["created"] == 0
    assert summary["counts"]["dropped_data"] == 4


@weaver_test()
def test_new_estate_summary_only_creates(tmp_path):
    repository = full_estate(tmp_path / "repo")
    bindings = _bindings()
    found = _inventories(
        repository, {b.item: b.to_bound_target() for b in bindings.entries}
    )
    empty = {
        i: replace(
            v,
            schemas=(),
            folder_schemas=(),
            tables=(),
            views=(),
            folders=(),
            files=(),
            procedures=(),
        )
        for i, v in found.items()
    }
    result = preview(repository, tmp_path / "plan", Catalogue({}), inventories=empty)
    summary = physical_summary(result.to_mapping())
    counts = summary["counts"]
    assert counts["created"] and not counts["dropped_data"]
    assert not counts["dropped_definition"]
    assert "DWG.Customer" in groups(summary, "Sales_LH")[("created", "table", None)]


@weaver_test()
def test_removed_table_is_data_lost_without_rebuild(tmp_path):
    from test_build_fixed_point_cycle import PRESENTED

    repository = full_estate(tmp_path / "repo")
    catalogue = installed_catalogue(repository)
    found = _inventories(
        repository, {b.item: b.to_bound_target() for b in _bindings().entries}
    )
    found = {
        i: replace(v, runtime_references=PRESENTED) if v.kind == "lakehouse" else v
        for i, v in found.items()
    }
    (tmp_path / "repo/Lakehouse/Sales/Tables/DWG.Summary.sql").unlink()
    repository = parse_item_repository(Location(str(tmp_path / "repo")))
    result = preview(repository, tmp_path / "plan", catalogue, inventories=found)
    sales = groups(physical_summary(result.to_mapping()), "Sales_LH")
    assert "DWG.Summary" in sales[("dropped_data", "table", "removed")]


@weaver_test()
def test_pruned_procedures_are_definition_only_drops(tmp_path):
    _bundle, planned = _plan(
        _after(tmp_path),
        tmp_path,
        installed=_before(tmp_path),
        catalogue_from=_after(tmp_path / "claims"),
    )
    summary = physical_summary(planned.to_mapping())
    dropped = groups(summary, "Reporting_WH")[
        ("dropped_definition", "stored_procedure", None)
    ]
    assert set(dropped) == OLD_PROCEDURES | set(HAND_WRITTEN)
    assert not [
        g
        for item in summary["items"]
        for g in item["groups"]
        if g["object_kind"] == "stored_procedure"
        and g["category"] != "dropped_definition"
        and set(g["names"]) & set(dropped)
    ]


def action(kind, *changes, target=LAKEHOUSE, uncertainty=None):
    return {
        "kind": kind,
        "target_id": target,
        "resource_node_id": None,
        "uncertainty": uncertainty,
        "physical_changes": [
            {
                "target_id": target,
                "effect": effect,
                "object_kind": object_kind,
                "name": name,
                "object_id": f"Lakehouse/Sales/Tables/{name}",
                "classification": classification,
            }
            for effect, object_kind, name, classification in changes
        ],
    }


def mapping(actions, *, prohibited=(), objects=()):
    return {
        "plan": {
            "targets": [
                {
                    "id": LAKEHOUSE,
                    "item_name": "Sales_LH",
                    "logical_item_type": "Lakehouse",
                    "logical_item_name": "Sales",
                },
                {
                    "id": "semantic",
                    "item_name": "Sales_Model",
                    "logical_item_type": "SemanticModel",
                    "logical_item_name": "Sales",
                },
            ],
            "build_envelope": {"selection": {"prohibited": list(prohibited)}},
        },
        "objects": list(objects),
        "actions": actions,
        "no_op": not actions,
        "certification": {"withdraw_before_work": ["a"], "publish_after_success": []},
        "validation_definitions": {"publish": [{"object_id": "b"}], "remove": []},
        "omitted_nodes": [],
    }


def protected_object(name):
    return {
        "identity": f"Lakehouse/Sales/Tables/{name}",
        "classification": "prohibited",
        "target_id": LAKEHOUSE,
        "physical_name": name,
        "physical_area": "Tables",
    }


@weaver_test()
def test_shortcut_removal_and_materialisation_retain_their_source():
    summary = physical_summary(
        mapping(
            [
                action("drop_shortcut", ("remove", "table", "Raw.Borrowed", "drop")),
                action(
                    "materialise_mirror",
                    ("add", "table", "Raw.Kept", "materialise"),
                ),
            ],
            prohibited=["Lakehouse/Sales/Tables/Raw.Kept"],
            objects=[protected_object("Raw.Kept")],
        )
    )
    sales = groups(summary, "Sales_LH")
    assert sales == {
        ("dropped_definition", "table", "shortcut"): ["Raw.Borrowed"],
        ("materialised", "table", None): ["Raw.Kept"],
        ("kept", "table", None): ["Raw.Kept"],
    }
    assert summary["protected_dropped"] == []


@weaver_test()
def test_runtime_folder_removal_is_definition_only_and_authored_folder_loses_data():
    summary = physical_summary(
        mapping(
            [
                action(
                    "prune_folder",
                    ("remove", "folder", "_.Load", "drop"),
                    ("remove", "folder_schema", "_", "drop"),
                    ("remove", "folder", "Raw.Old", "drop"),
                )
            ]
        )
    )
    assert groups(summary, "Sales_LH") == {
        ("dropped_data", "folder", "removed"): ["Raw.Old"],
        ("dropped_definition", "folder", None): ["_.Load"],
        ("dropped_definition", "folder_schema", None): ["_"],
    }


@weaver_test()
def test_a_protected_object_reached_by_a_removal_is_named():
    summary = physical_summary(
        mapping(
            [action("drop_table", ("remove", "table", "Raw.Kept", "drop"))],
            prohibited=["Lakehouse/Sales/Tables/Raw.Kept"],
            objects=[protected_object("Raw.Kept")],
        )
    )
    assert summary["protected_dropped"] == ["Lakehouse/Sales/Tables/Raw.Kept"]
    # It stays with the drop that reaches it, never also kept.
    (group,) = summary["items"][0]["groups"]
    assert (group["category"], group["names"], group["protected"]) == (
        "dropped_data",
        ["Raw.Kept"],
        ["Raw.Kept"],
    )


@weaver_test()
def test_semantic_model_deployment_is_an_update_that_may_purge_model_data():
    deployed = action("semantic_model", target="semantic")
    summary = physical_summary(mapping([deployed]))
    assert groups(summary, "Sales_Model") == {
        ("updated", "semantic_model", "model_data"): ["Sales_Model"]
    }


def text(preview_mapping):
    return render_plan(plan_frame(preview_mapping, "Demo"))


#: A shouted keyword, as in "DROP" or "CREATE".
SHOUTED = re.compile(r"\b[A-Z]{3,}\b")


def shouted(output):
    """Shouted words outside the object names listed under each count."""

    return [
        word
        for line in output.splitlines()
        if not line.startswith("      ")
        for word in SHOUTED.findall(line)
    ]


@weaver_test()
def test_edited_estate_reads_as_the_shared_frame(tmp_path):
    output = edited(tmp_path).summary()
    lines = output.splitlines()
    assert lines[0] == "Build plan (dry run) — Workspace Demo"
    assert "Lakehouse/Sales → Sales_LH" in lines
    assert "  Drop, data lost" in lines
    assert "    2 tables, recreated empty for the next load to refill" in lines
    assert "    1 folder, recreated empty for the next load to refill" in lines
    assert "      Raw.CustomerCsv" in lines
    # Weaver's `_` objects are machinery: never named, counted or summarised.
    assert "_.Load" not in output and "_.Bookmark" not in output
    assert "runtime" not in output and "Weaver" not in output
    assert re.search(r"^  Drop, data lost +4$", output, re.MULTILINE)
    assert lines[-3:] == [
        "Run weaver build without --dry-run to apply this plan, "
        "then weaver load to refill what it empties.",
        "Nothing was changed.",
        "--json gives every action.",
    ]
    for noise in (
        "Objects ",
        "certification",
        "Certification",
        "Bundle",
        "runtime compatibility",
        "determined at execution",
        "--verbose",
        "Tables/",
        "Files/",
        "load:",
        "refresh:",
        "succeeded",
        "validated",
        "passed",
    ):
        assert noise not in output, noise
    assert not shouted(output)
    assert str(edited(tmp_path / "again")) == output.replace(
        str(tmp_path), str(tmp_path / "again")
    )


@weaver_test()
def test_a_whole_plan_no_op_says_so_without_totals(tmp_path):
    repository = full_estate(tmp_path / "repo")
    output = preview(
        repository, tmp_path / "plan", installed_catalogue(repository)
    ).summary()
    assert "\nNo changes.\n" in output and "Totals" not in output
    assert "objects left out (unchanged or not selected)." in output
    assert "without --dry-run" not in output
    assert output.endswith("Nothing was changed.\n--json gives every action.")


@weaver_test()
def test_summary_caps_names_and_counts_first():
    count = NAME_LIMIT + 3
    views = [("add", "view", f"DWG.V{n:02d}", "create") for n in range(count)]
    output = text(mapping([action("build_view", *views)]))
    assert "Lakehouse/Sales → Sales_LH" in output
    assert f"  Create\n    {count} views\n      DWG.V00\n" in output
    assert f"DWG.V{NAME_LIMIT - 1:02d}" in output
    assert f"DWG.V{NAME_LIMIT:02d}" not in output
    assert "      and 3 more" in output


@weaver_test()
def test_summary_says_what_shortcuts_materialisation_and_protection_keep():
    output = text(
        mapping(
            [
                action("drop_shortcut", ("remove", "table", "Raw.Borrowed", "drop")),
                action(
                    "materialise_mirror", ("add", "table", "Raw.Copied", "materialise")
                ),
            ],
            prohibited=["Lakehouse/Sales/Tables/Raw.Kept"],
            objects=[protected_object("Raw.Kept")],
        )
    )
    assert "  Drop, definition only\n    1 table shortcut, source data kept" in output
    assert "  Materialise (source kept)\n    1 table, copied from" in output
    assert "  Keep\n    1 table, Prohibit rebuild\n      Raw.Kept\n" in output
    assert "Raw.Kept (Prohibit rebuild)" not in output


@weaver_test()
def test_a_protected_object_a_removal_reaches_is_marked_in_its_drop_group():
    output = text(
        mapping(
            [action("drop_table", ("remove", "table", "Raw.Kept", "drop"))],
            prohibited=["Lakehouse/Sales/Tables/Raw.Kept"],
            objects=[protected_object("Raw.Kept")],
        )
    )
    assert (
        "  Drop, data lost\n"
        "    1 table, removed along with the data\n"
        "      Raw.Kept (Prohibit rebuild)\n"
    ) in output
    assert "Keep" not in output and "would be dropped" not in output
    # Nothing a removal empties is refilled.
    assert "weaver load" not in output


@weaver_test()
def test_runtime_objects_stay_out_of_items_and_totals():
    output = text(
        mapping(
            [
                action(
                    "prune_folder",
                    ("remove", "folder", "_.Load", "drop"),
                    ("remove", "folder_schema", "_", "drop"),
                ),
                action("build_file", ("add", "file", "_/Load/Files/X.py", "create")),
            ]
        )
    )
    assert "\nNo changes to the project's objects.\n" in output
    assert "Sales_LH" not in output and "_.Load" not in output
    assert "Totals" not in output and "runtime" not in output


@weaver_test()
def test_semantic_model_redeployment_says_model_data_may_clear():
    output = text(mapping([action("semantic_model", target="semantic")]))
    assert "SemanticModel/Sales → Sales_Model\n  Update\n    1 semantic model, " in (
        output
    )
    assert "Power BI may clear model data until the next refresh" in output
    # Only the totals the plan has; nothing is lost, so no zero line says so.
    assert "\nTotals\n  Update      1\n" in output and "Drop" not in output


@weaver_test()
def test_left_out_counts_omitted_and_untouched_unchanged_objects():
    untouched = {
        "identity": "Lakehouse/Sales/Tables/DWG.Old",
        "classification": "unchanged",
        "selected_for_build": False,
        "selected_for_drop": False,
    }
    deployed = dict(untouched, identity="x", selected_for_build=True)
    preview_mapping = mapping([], objects=[untouched, deployed])
    preview_mapping["omitted_nodes"] = [{"node_id": "y", "reason": "target_unbound"}]
    assert physical_summary(preview_mapping)["left_out"] == 2
    assert "2 objects left out (unchanged or not selected)." in text(preview_mapping)


@pytest.mark.parametrize("json_output", [False, True])
@weaver_test()
def test_cli_prints_the_core_summary(tmp_path, monkeypatch, capsys, json_output):
    cli = importlib.import_module("weaver_cli.main")
    planned = edited(tmp_path)
    result = SimpleNamespace(
        to_mapping=lambda: {"preview": planned.to_mapping()},
        dry_run=True,
        preview=planned,
        succeeded=True,
        errors=(),
    )
    session = SimpleNamespace(workspace=None)

    @contextmanager
    def running(*args, **kwargs):
        yield session

    monkeypatch.setattr(cli, "_resolve_workspace", lambda args: None)
    monkeypatch.setattr(cli, "_running_session", running)
    monkeypatch.setattr(cli, "_command_context", lambda workspace: {})
    monkeypatch.setattr(cli.weaver, "build", lambda *a, **k: result)
    args = build_parser().parse_args(
        ["build", str(tmp_path), "--dry-run"] + (["--json"] if json_output else [])
    )
    assert cli.handle_build(args) == 0
    output = capsys.readouterr().out
    if json_output:
        assert "Build plan (dry run)" not in output and '"actions"' in output
    else:
        assert output == planned.summary() + "\n"


@weaver_test()
def test_build_has_no_verbose_flag(capsys):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["build", ".", "--dry-run", "--verbose"])
    capsys.readouterr()
    with pytest.raises(SystemExit):
        build_parser().parse_args(["build", "--help"])
    assert "--verbose" not in capsys.readouterr().out
