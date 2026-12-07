"""The dry-run summary states what a Build does to each object, as planned.

The planner emits one effect where it classifies an authored object, and prune
emits one for each object it removes. The text is those effects grouped into the
shared dry-run frame; the CLI only prints ``BuildResult.summary()``.
"""

import importlib
import re
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from factories import bound_target, full_estate, target_inventory
from support.weaver_test import weaver_test
from test_build_fixed_point_cycle import _bindings, _inventories, installed_catalogue
from test_build_preview_representation import preview
from test_lakehouse_mirror_lifecycle_cycle import _selective

from weaver.build_bundle.changes import apply_to
from weaver.build_bundle.effects import (
    AREA_WITH_FOLDERS,
    AREA_WITH_SOME_SHORTCUTS,
    DATA_LOST,
    DEFINITION_ONLY,
    LAST_REJECTS,
    LAST_STAGING,
    MODEL_DATA,
    REBUILT,
    SCHEMA_WITH_SOME_SHORTCUTS,
    SCHEMA_WITH_TABLES,
    SCHEMA_WITH_VIEWS,
    SHORTCUT_ONLY,
    WITH_SHORTCUTS,
    PlannedEffect,
)
from weaver.build_bundle.preview import effects_frame
from weaver.build_bundle.prune import _Managed, render_lakehouse_inventory_prune
from weaver.catalogue.state import Catalogue
from weaver.declaration import parse_item_repository
from weaver.dry_run import (
    CREATED,
    DROPPED_DATA,
    KEPT,
    MATERIALISED,
    NAME_LIMIT,
    PROHIBIT_REBUILD,
    PRUNED,
    UPDATED,
    render_plan,
)
from weaver.locations import Location
from weaver.operations.build import BuildResult
from weaver_cli.main import build_parser

SALES = SimpleNamespace(
    id="sales",
    item_name="Sales_LH",
    logical_item_type="Lakehouse",
    logical_item_name="Sales",
)
MODEL = SimpleNamespace(
    id="model",
    item_name="Sales_Model",
    logical_item_type="SemanticModel",
    logical_item_name="Sales",
)


def grouped(effects, target_name):
    """``{(consequence, kind, detail): names}`` for one target's effects."""

    groups = {}
    for effect in effects:
        if effect.target_id.endswith(target_name):
            key = (effect.consequence, effect.kind, effect.detail)
            groups.setdefault(key, []).append(effect.name)
    return {key: sorted(names) for key, names in groups.items()}


def edited(tmp_path):
    repository = full_estate(tmp_path / "repo")
    catalogue = installed_catalogue(repository)
    rows = {item: dict(tables) for item, tables in catalogue.rows.items()}
    for tables in rows.values():
        tables["Registry"] = tuple(
            dict(row, signature="previous") for row in tables["Registry"]
        )
    return preview(repository, tmp_path / "plan", Catalogue(rows))


def text(effects, *, no_op=False, left_out=0):
    return render_plan(
        effects_frame(effects, (SALES, MODEL), "Demo", no_op=no_op, left_out=left_out)
    )


# --- what the planner decides -------------------------------------------------


@weaver_test()
def test_rebuilt_tables_and_folders_lose_data_and_replaced_views_update(tmp_path):
    effects = edited(tmp_path).effects
    assert grouped(effects, "Sales_LH") == {
        (DROPPED_DATA, "table", REBUILT): ["DWG.Customer", "DWG.Summary"],
        (DROPPED_DATA, "folder", REBUILT): ["Raw.CustomerCsv"],
        (UPDATED, "view", None): ["DWG.ActiveCustomer"],
    }
    assert grouped(effects, "Reporting_WH") == {
        (DROPPED_DATA, "table", REBUILT): ["Sales.Customer"],
        (UPDATED, "view", None): ["Sales.Live"],
    }
    # Weaver's runtime artefacts and the catalogue emit nothing.
    assert not [e for e in effects if e.name.startswith("_")]
    assert all(e.needs_load for e in effects if e.consequence == DROPPED_DATA)


@weaver_test()
def test_new_estate_only_creates(tmp_path):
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
    assert {e.consequence for e in result.effects} == {CREATED}
    sales = grouped(result.effects, "Sales_LH")
    assert "DWG.Customer" in sales[(CREATED, "table", None)]
    assert "DWG" in sales[(CREATED, "schema", None)]
    assert not [e for e in result.effects if e.name in ("_", "dbo")]


@weaver_test()
def test_a_table_the_project_no_longer_declares_is_pruned_with_its_data(tmp_path):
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
    sales = grouped(result.effects, "Sales_LH")
    assert sales[(PRUNED, "table", DATA_LOST)] == ["DWG.Summary"]
    output = result.summary()
    assert "  Prune\n    1 table, data lost\n      DWG.Summary\n" in output


@weaver_test()
def test_a_shortcut_replaced_by_an_owned_table_keeps_its_source(tmp_path):
    """Not data loss: the new table is empty until the next load fills it."""

    _reconciliation, bundle = _selective(tmp_path)
    (customer,) = [e for e in bundle.effects if e.name == "DWG.Customer"]
    assert customer.consequence == UPDATED
    assert customer.detail == "shortcut replaced by empty table; source data kept"
    assert customer.needs_load
    output = text([replace(customer, target_id="sales")])
    assert "content kept" not in output and "Drop" not in output
    assert ", then weaver load to refill what it empties." in output


@weaver_test()
def test_a_lakehouse_schema_dropped_with_cascade_loses_the_tables_in_it():
    target = bound_target(id="sales")
    effects = []
    actions, _changes = render_lakehouse_inventory_prune(
        target,
        target_inventory(
            target_id="sales",
            schemas=("DWG", "Old"),
            tables=("DWG.Customer", "Old.Orders", "Old.Lines"),
            views=("Old.Recent",),
        ),
        _Managed(
            schemas=frozenset({"dwg"}),
            folder_schemas=frozenset(),
            folders=frozenset(),
            tables=frozenset({"dwg.customer"}),
            views=frozenset(),
            declared_objects=frozenset({"dwg.customer"}),
        ),
        {},
        effects=effects,
    )
    assert [a.kind for a in actions] == ["prune_schema"]
    assert grouped(effects, "sales") == {
        (PRUNED, "schema", SCHEMA_WITH_TABLES): ["Old"],
        (PRUNED, "table", DATA_LOST): ["Old.Lines", "Old.Orders"],
        (PRUNED, "view", DEFINITION_ONLY): ["Old.Recent"],
    }
    output = text([replace(e, target_id="sales") for e in effects])
    assert "    1 schema, with the tables in it, data lost\n      Old\n" in output
    assert "definition only\n      Old\n" not in output


@weaver_test()
def test_a_pruned_shortcut_keeps_its_source_data():
    """Removing a shortcut removes only the shortcut, as after a Mirror."""

    target = bound_target(id="sales")
    effects = []
    inventory = replace(
        target_inventory(
            target_id="sales",
            schemas=("Abs",),
            folder_schemas=("Abs",),
            tables=("Abs.Owned", "Abs.Borrowed"),
            folders=("Abs.OwnedXlsx", "Abs.BorrowedXlsx"),
        ),
        shortcut_tables=("Abs.Borrowed",),
        shortcut_folders=("Abs.BorrowedXlsx",),
    )
    _actions, changes = render_lakehouse_inventory_prune(
        target,
        inventory,
        _Managed(
            schemas=frozenset({"abs"}),
            folder_schemas=frozenset({"abs"}),
            folders=frozenset(),
            tables=frozenset(),
            views=frozenset(),
            declared_objects=frozenset(),
        ),
        {},
        effects=effects,
    )
    assert grouped(effects, "sales") == {
        (PRUNED, "table", DATA_LOST): ["Abs.Owned"],
        (PRUNED, "table", SHORTCUT_ONLY): ["Abs.Borrowed"],
        (PRUNED, "folder", DATA_LOST): ["Abs.OwnedXlsx"],
        (PRUNED, "folder", SHORTCUT_ONLY): ["Abs.BorrowedXlsx"],
    }
    output = text([replace(e, target_id="sales") for e in effects])
    assert (
        "    1 table, shortcut only; source data kept\n      Abs.Borrowed\n" in output
    )
    assert "    1 table, data lost\n      Abs.Owned\n" in output
    assert "    1 folder, shortcut only; source data kept\n" in output

    # A pruned shortcut leaves the inventory with its object.
    pruned = apply_to(inventory, changes)
    assert pruned.tables == pruned.shortcut_tables == ()
    assert pruned.folders == pruned.shortcut_folders == ()


#: An unmanaged schema, by what its tables are: what the dry run says about the
#: schema, and each table with what it loses.
TABLE_SCHEMA_CASES = {
    "empty": ((), (), (), DEFINITION_ONLY),
    "views only": ((), (), ("Old.Recent",), SCHEMA_WITH_VIEWS),
    "owned tables": (("Old.Orders", "Old.Lines"), (), (), SCHEMA_WITH_TABLES),
    "table shortcuts only": (
        ("Old.Orders", "Old.Lines"),
        ("Old.Orders", "Old.Lines"),
        (),
        WITH_SHORTCUTS,
    ),
    "table shortcuts and a view": (
        ("Old.Orders",),
        ("Old.Orders",),
        ("Old.Recent",),
        WITH_SHORTCUTS,
    ),
    "mixed": (
        ("Old.Orders", "Old.Lines"),
        ("Old.Orders",),
        ("Old.Recent",),
        SCHEMA_WITH_SOME_SHORTCUTS,
    ),
}


@pytest.mark.parametrize("case", sorted(TABLE_SCHEMA_CASES))
@weaver_test()
def test_a_schema_dropped_with_cascade_says_which_tables_lose_data(case):
    """``DROP SCHEMA ... CASCADE`` removes a table shortcut, not its source."""

    tables, shortcuts, views, detail = TABLE_SCHEMA_CASES[case]
    target = bound_target(id="sales")
    effects = []
    actions, _changes = render_lakehouse_inventory_prune(
        target,
        replace(
            target_inventory(
                target_id="sales",
                schemas=("DWG", "Old"),
                tables=("DWG.Customer", *tables),
                views=views,
            ),
            shortcut_tables=shortcuts,
        ),
        _Managed(
            schemas=frozenset({"dwg"}),
            folder_schemas=frozenset(),
            folders=frozenset(),
            tables=frozenset({"dwg.customer"}),
            views=frozenset(),
            declared_objects=frozenset({"dwg.customer"}),
        ),
        {},
        effects=effects,
    )

    assert [a.kind for a in actions] == ["prune_schema"]
    expected = {(PRUNED, "schema", detail): ["Old"]}
    for name in tables:
        label = SHORTCUT_ONLY if name in shortcuts else DATA_LOST
        expected.setdefault((PRUNED, "table", label), []).append(name)
    if views:
        expected[(PRUNED, "view", DEFINITION_ONLY)] = list(views)
    assert grouped(effects, "sales") == {k: sorted(v) for k, v in expected.items()}
    output = text([replace(e, target_id="sales") for e in effects])
    assert f"    1 schema, {detail}\n      Old\n" in output
    if shortcuts and len(shortcuts) == len(tables):
        assert "data lost" not in output


#: An unmanaged Files schema, by what its Folders are: what the dry run says
#: about the schema, and the Folders it lists with what each loses.
FILES_SCHEMA_CASES = {
    "empty": ((), (), AREA_WITH_FOLDERS, {}),
    "owned folders only": (
        ("Raw.Owned", "Raw.Older"),
        (),
        AREA_WITH_FOLDERS,
        {},
    ),
    "one shortcut": (("Raw.Pointer",), ("Raw.Pointer",), WITH_SHORTCUTS, {}),
    "shortcuts only": (
        ("Raw.Pointer", "Raw.Other"),
        ("Raw.Pointer", "Raw.Other"),
        WITH_SHORTCUTS,
        {},
    ),
    "mixed": (
        ("Raw.Owned", "Raw.Pointer", "Raw.Older"),
        ("Raw.Pointer",),
        AREA_WITH_SOME_SHORTCUTS,
        {
            (PRUNED, "folder", DATA_LOST): ["Raw.Older", "Raw.Owned"],
            (PRUNED, "folder", SHORTCUT_ONLY): ["Raw.Pointer"],
        },
    ),
}


@pytest.mark.parametrize("case", sorted(FILES_SCHEMA_CASES))
@weaver_test()
def test_a_pruned_files_schema_says_which_folders_lose_data(case):
    """Removing a Files schema removes a shortcut in it, never its source.

    The directory goes in one recursive delete, and OneLake does not cascade
    that into a shortcut's target. So a schema of shortcuts loses no data, and
    a mixed one lists its Folders with what each loses.
    """

    folders, shortcuts, detail, listed = FILES_SCHEMA_CASES[case]
    target = bound_target(id="sales")
    effects = []
    actions, changes = render_lakehouse_inventory_prune(
        target,
        replace(
            target_inventory(
                target_id="sales",
                folder_schemas=("Kept", "Raw"),
                folders=("Kept.Csv", *folders),
            ),
            shortcut_folders=shortcuts,
        ),
        _Managed(
            schemas=frozenset(),
            folder_schemas=frozenset({"kept"}),
            folders=frozenset({"kept.csv"}),
            tables=frozenset(),
            views=frozenset(),
            declared_objects=frozenset(),
        ),
        {},
        effects=effects,
    )

    # One removal whatever the schema holds: the directory.
    assert [(a.kind, a.resource_node_id) for a in actions] == [
        ("prune_folder", "folder:Raw")
    ]
    assert [(c.object_kind, c.name) for c in changes] == [("folder_schema", "Raw")]
    assert grouped(effects, "sales") == {
        (PRUNED, "folder_schema", detail): ["Raw"],
        **listed,
    }
    output = text([replace(e, target_id="sales") for e in effects])
    assert f"    1 Files schema, {detail}\n      Raw\n" in output
    if shortcuts and len(shortcuts) == len(folders):
        assert "data lost" not in output
    if listed:
        assert "    2 folders, data lost\n      Raw.Older\n      Raw.Owned\n" in output
        assert (
            "    1 folder, shortcut only; source data kept\n      Raw.Pointer\n"
            in output
        )


@weaver_test()
def test_prune_leaves_out_weaver_machinery_but_not_what_was_written_by_hand():
    target = bound_target(id="sales")
    effects = []
    render_lakehouse_inventory_prune(
        target,
        target_inventory(
            target_id="sales",
            folder_schemas=("_", "Raw"),
            folders=("_.Load", "Raw.Old"),
        ),
        _Managed(
            schemas=frozenset(),
            folder_schemas=frozenset({"raw"}),
            folders=frozenset(),
            tables=frozenset(),
            views=frozenset(),
            declared_objects=frozenset(),
        ),
        {},
        effects=effects,
    )
    assert grouped(effects, "sales") == {(PRUNED, "folder", DATA_LOST): ["Raw.Old"]}


@weaver_test()
def test_prune_names_what_a_load_left_behind():
    """Build reconciles a load's rejects and staging away, and says so.

    A name with the same suffix beside no managed object is the user's data.
    """

    target = bound_target(id="sales")
    effects = []
    render_lakehouse_inventory_prune(
        target,
        target_inventory(
            target_id="sales",
            schemas=("Raw",),
            tables=(
                "Raw.Reading_Reject",
                "Raw.Reading_Staging",
                "Raw.Old",
                "Raw.Order_Staging",
            ),
            folder_schemas=("Raw",),
            folders=("Raw.Landing_Reject", "Raw.Inbox_Reject"),
        ),
        _Managed(
            schemas=frozenset({"raw"}),
            folder_schemas=frozenset({"raw"}),
            folders=frozenset({"raw.landing"}),
            tables=frozenset({"raw.reading"}),
            views=frozenset(),
            declared_objects=frozenset({"raw.reading"}),
        ),
        {},
        effects=effects,
    )
    assert grouped(effects, "sales") == {
        (PRUNED, "table", LAST_REJECTS): ["Raw.Reading_Reject"],
        (PRUNED, "table", LAST_STAGING): ["Raw.Reading_Staging"],
        (PRUNED, "table", DATA_LOST): ["Raw.Old", "Raw.Order_Staging"],
        (PRUNED, "folder", LAST_REJECTS): ["Raw.Landing_Reject"],
        (PRUNED, "folder", DATA_LOST): ["Raw.Inbox_Reject"],
    }


@weaver_test()
def test_left_out_counts_the_project_objects_only(tmp_path):
    """The full estate authors six objects; the catalogue and ``_`` are not its."""

    repository = full_estate(tmp_path / "repo")
    no_op = preview(repository, tmp_path / "plan", installed_catalogue(repository))
    assert no_op.left_out == 6
    assert "\n6 objects left out (unchanged or not selected).\n" in no_op.summary()
    assert edited(tmp_path / "all").left_out == 0
    assert "left out" not in edited(tmp_path / "again").summary()


# --- the frame ----------------------------------------------------------------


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
    # Each object says why the Build reached it.
    assert "      Raw.CustomerCsv (changed)" in lines
    # Weaver's `_` objects are machinery: never named or grouped. One note
    # counts the generated artefacts, because reinstalling them takes time.
    assert "_.Load" not in output and "_.Bookmark" not in output
    assert "runtime" not in output
    mentions = [line for line in lines if "Weaver" in line]
    assert mentions == ["Weaver also installs 7 generated load and test artefacts."]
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
        "content kept",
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
    assert "without --dry-run" not in output
    assert output.endswith("Nothing was changed.\n--json gives every action.")


@weaver_test()
def test_summary_caps_names_and_counts_first():
    count = NAME_LIMIT + 3
    output = text(
        [PlannedEffect("sales", CREATED, "view", f"DWG.V{n:02d}") for n in range(count)]
    )
    assert "Lakehouse/Sales → Sales_LH" in output
    assert f"  Create\n    {count} views\n      DWG.V00\n" in output
    assert f"DWG.V{NAME_LIMIT - 1:02d}" in output
    assert f"DWG.V{NAME_LIMIT:02d}" not in output
    assert "      and 3 more" in output


@weaver_test()
def test_materialisation_and_protection_say_what_they_keep():
    output = text(
        [
            PlannedEffect(
                "sales",
                MATERIALISED,
                "table",
                "Raw.Copied",
                "copied from the mirror source",
                protected=True,
            ),
            PlannedEffect(
                "sales", KEPT, "table", "Raw.Kept", PROHIBIT_REBUILD, protected=True
            ),
        ]
    )
    assert "  Materialise (source kept)\n    1 table, copied from" in output
    assert "  Keep\n    1 table, Prohibit rebuild\n      Raw.Kept\n" in output
    assert "(Prohibit rebuild)" not in output


@weaver_test()
def test_a_protected_object_a_removal_reaches_is_marked_in_its_drop_group():
    output = text(
        [
            PlannedEffect(
                "sales",
                DROPPED_DATA,
                "table",
                "Raw.Kept",
                "removed along with the data",
                protected=True,
            ),
            PlannedEffect(
                "sales", DROPPED_DATA, "table", "Raw.A", "removed along with the data"
            ),
        ]
    )
    assert (
        "  Drop, data lost\n"
        "    2 tables, removed along with the data\n"
        "      Raw.Kept (Prohibit rebuild)\n"
        "      Raw.A\n"
    ) in output
    assert "Keep" not in output
    # Nothing a removal empties is refilled.
    assert "weaver load" not in output


@weaver_test()
def test_a_plan_of_only_machinery_has_no_changes_to_the_project():
    output = text([])
    assert "\nNo changes to the project's objects.\n" in output
    assert "Sales_LH" not in output and "Totals" not in output


@weaver_test()
def test_semantic_model_redeployment_says_power_bi_may_clear_model_data():
    output = text(
        [PlannedEffect("model", UPDATED, "semantic_model", "Sales_Model", MODEL_DATA)]
    )
    assert "SemanticModel/Sales → Sales_Model\n  Update\n    1 semantic model, " in (
        output
    )
    assert "Power BI may clear model data until the next refresh" in output
    # Only the totals the plan has; nothing is lost, so no zero line says so.
    assert "\nTotals\n  Update      1\n" in output and "Drop" not in output


# --- the result ---------------------------------------------------------------


@weaver_test()
def test_a_dry_run_build_result_reads_as_its_plan(tmp_path):
    planned = edited(tmp_path)
    result = BuildResult(
        source="repo",
        items=(),
        bundle_id=planned.plan.bundle_id,
        installation=False,
        bundle_path=None,
        status="succeeded",
        dry_run=True,
        preview=planned,
    )
    assert result.summary() == planned.summary() == str(result)


@weaver_test()
def test_an_executed_build_result_never_reads_as_a_plan():
    result = BuildResult(
        source="repo",
        items=("Lakehouse/Sales",),
        bundle_id="b",
        installation=True,
        bundle_path=None,
        status="succeeded",
    )
    assert str(result) == repr(result) == result.summary()
    assert "dry run" not in result.summary()
    assert "Nothing was changed." not in result.summary()


@pytest.mark.parametrize("json_output", [False, True])
@weaver_test()
def test_cli_prints_the_core_summary(tmp_path, monkeypatch, capsys, json_output):
    cli = importlib.import_module("weaver_cli.main")
    planned = edited(tmp_path)
    result = SimpleNamespace(
        to_mapping=lambda: {"preview": planned.to_mapping()},
        dry_run=True,
        summary=planned.summary,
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
