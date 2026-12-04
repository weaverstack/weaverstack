"""Wipe, unbind and mirror dry runs read in the shared frame.

Each says what an item loses, what is only a definition, and what is kept, in
the vocabulary of :mod:`weaver.dry_run`, and changes nothing.
"""

from __future__ import annotations

import re

import pytest
from support.weaver_test import weaver_test
from support.workspaces import given_workspace

from weaver.dry_run import CLOSING, render_plan
from weaver.locations import Location
from weaver.operations.wipe import (
    EMPTIED,
    PHYSICAL_ONLY,
    REMOVE,
    RUNTIME,
    UNBIND,
    WipeItemResult,
    WipePlan,
    WipeReport,
    WipeResult,
    WipeTarget,
    _lakehouse_contents,
)
from weaver.store import FilesystemStore

WORKSPACE = given_workspace(workspace="Analytics", catalogue="Warehouse/Weaver")

#: A shouted keyword, as in "DROP" or "FORGET".
SHOUTED = re.compile(r"\b[A-Z]{3,}\b")


def shouted(output: str) -> list[str]:
    return SHOUTED.findall(output)


# --- what a Lakehouse would lose, counted from the dry run's enumeration ------


def _tree(root, paths):
    for path in paths:
        target = root / path
        if path.endswith("/"):
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("x")


@weaver_test()
def test_a_lakehouse_census_counts_tables_folders_files_and_shortcuts(tmp_path):
    _tree(
        tmp_path / "Tables",
        [
            "dbo/Fabric/",
            "Sales/Orders/_delta_log/",
            "Sales/Customers/",
            "Sales/Portable/",
            "_/Bookmark/",
            "_/LoadStatus/",
            "Empty/",
        ],
    )
    _tree(
        tmp_path / "Files",
        ["Landing/Incoming/", "Landing/Archive/", "Landing/readme.txt", "notes.csv"],
    )
    reports = (
        WipeReport(
            "folder:Landing",
            Location(str(tmp_path / "Files")),
            ("shortcut:Files/External/Feed", "Landing", "notes.csv"),
            dry_run=True,
        ),
        WipeReport(
            "delta:Landing",
            Location(str(tmp_path / "Tables")),
            ("shortcut:Tables/Sales/Portable", "Empty", "Sales", "_"),
            dry_run=True,
        ),
    )

    assert _lakehouse_contents(reports, FilesystemStore()) == {
        "folder_shortcut": 1,
        "folder": 2,
        "file": 2,
        "table_shortcut": 1,
        "schema": 1,
        "table": 2,
        RUNTIME: 2,
    }


# --- wipe ---------------------------------------------------------------------


def _wipe_plan(*targets, action=REMOVE, unbound=()) -> WipePlan:
    return WipePlan(
        workspace=WORKSPACE,
        targets=tuple(WipeTarget.parse(value) for value in targets),
        catalogue="Warehouse/Weaver",
        catalogue_action=action,
        unbound=unbound,
        installed={"Lakehouse/Landing_LH": ("Lakehouse/Landing",)},
    )


def _dry_run(plan: WipePlan, **contents) -> WipeResult:
    return WipeResult(
        workspace="Analytics",
        items=tuple(
            WipeItemResult(
                target=str(target),
                outcome=EMPTIED,
                is_catalogue=plan.is_catalogue(target),
                contents=contents.get(target.physical_name),
            )
            for target in plan.targets
        ),
        plan=plan,
        dry_run=True,
    )


LANDING = {
    "table": 12,
    "folder": 3,
    "file": 1,
    "table_shortcut": 2,
    RUNTIME: 4,
}


@weaver_test()
def test_a_wipe_that_removes_the_catalogue_says_every_record_goes():
    plan = _wipe_plan("Lakehouse/Landing_LH", "Warehouse/Weaver")

    assert _dry_run(plan, Landing_LH=LANDING).summary() == "\n".join(
        [
            "Wipe plan (dry run) — Workspace Analytics",
            "",
            "Lakehouse/Landing → Landing_LH",
            "  Drop, data lost",
            "    12 tables",
            "    3 folders",
            "    1 file",
            "  Drop, definition only",
            "    2 table shortcuts, source data kept",
            "",
            "Warehouse/Weaver (catalogue, emptied last)",
            "  Drop, data lost",
            "    every item's rows in Warehouse/Weaver, with all load and test "
            "history; the next build starts as a first build",
            "    every other schema in the Warehouse, with its tables, views, "
            "procedures and functions and their data",
            "",
            "Run weaver wipe without --dry-run to empty these items; "
            "--yes skips the confirmation.",
            *CLOSING,
        ]
    )


@weaver_test()
def test_a_wipe_that_unbinds_keeps_the_catalogue_and_its_history():
    plan = _wipe_plan(
        "Lakehouse/Landing_LH", action=UNBIND, unbound=("Lakehouse/Landing_LH",)
    )

    lines = _dry_run(plan, Landing_LH={"table": 1}).summary().splitlines()

    at = lines.index("Warehouse/Weaver (catalogue, kept)")
    assert lines[at + 1 : at + 5] == [
        "  Drop, definition only",
        "    Lakehouse/Landing_LH's rows in Warehouse/Weaver, with its load "
        "progress (the next load starts from scratch), load and test status",
        "  Keep",
        "    Lakehouse/Landing_LH's log entries and load statistics",
    ]
    text = "\n".join(lines)
    # weaver wipe has no --prune-log; only weaver unbind does.
    assert "emptied last" not in text and "--prune-log" not in text


@weaver_test()
def test_a_warehouse_and_a_semantic_model_say_what_goes_and_what_stays():
    plan = WipePlan(
        workspace=WORKSPACE,
        targets=(
            WipeTarget.parse("Warehouse/Reporting"),
            WipeTarget.parse("SemanticModel/Sales"),
        ),
        catalogue="Warehouse/Weaver",
        catalogue_action=UNBIND,
        preserve_data_source=True,
    )
    result = WipeResult(
        workspace="Analytics",
        items=(
            WipeItemResult(target="Warehouse/Reporting", outcome=EMPTIED),
            WipeItemResult(
                target="SemanticModel/Sales",
                outcome=EMPTIED,
                reports=(
                    WipeReport(
                        "SemanticModel/Sales",
                        Location("semanticmodel://Sales"),
                        ("tables/Orders", "tables/Customers", "relationships/r1"),
                        dry_run=True,
                    ),
                ),
            ),
        ),
        plan=plan,
        dry_run=True,
    )

    text = result.summary()

    assert (
        "Warehouse/Reporting\n  Drop, data lost\n"
        "    every table, view, procedure and function, with their data"
    ) in text
    assert (
        "SemanticModel/Sales\n  Drop, definition only\n    2 tables\n"
        "    1 relationship\n  Keep\n    the semantic model, its definition "
        "reset to empty, keeping its data source in a hidden table"
    ) in text


@weaver_test()
def test_a_wipe_summary_shouts_nothing_and_names_no_inventory():
    plan = _wipe_plan("Lakehouse/Landing_LH", "Warehouse/Weaver")
    text = _dry_run(plan, Landing_LH=LANDING).summary()

    assert not shouted(text)
    for internal in ("claim", "Forget", "Installation", "Bookmark", "shortcut:"):
        assert internal not in text
    # Fabric's dbo schema and Weaver's own objects are not the project's.
    for machinery in ("dbo", "runtime", "Weaver's"):
        assert machinery not in text


@weaver_test()
def test_empty_schemas_and_files_areas_lose_no_data(tmp_path):
    _tree(tmp_path / "Tables", ["Empty/", "Linked/"])
    _tree(tmp_path / "Files", ["Landing/"])
    reports = (
        WipeReport(
            "folder:Landing",
            Location(str(tmp_path / "Files")),
            ("Landing",),
            dry_run=True,
        ),
        WipeReport(
            "delta:Landing",
            Location(str(tmp_path / "Tables")),
            ("shortcut:Tables/Linked/Orders", "Empty", "Linked"),
            dry_run=True,
        ),
    )
    contents = _lakehouse_contents(reports, FilesystemStore())
    assert contents == {"folder_schema": 1, "schema": 2, "table_shortcut": 1}

    text = _dry_run(_wipe_plan("Lakehouse/Landing_LH"), Landing_LH=contents).summary()
    assert (
        "  Drop, definition only\n"
        "    2 schemas, empty\n"
        "    1 Files schema, empty\n"
        "    1 table shortcut, source data kept\n"
    ) in text
    assert "Drop, data lost" not in text


@weaver_test()
def test_emptying_the_catalogue_physically_does_not_claim_its_rows_survive():
    plan = _wipe_plan("Lakehouse/Landing_LH", "Warehouse/Weaver", action=PHYSICAL_ONLY)
    text = _dry_run(plan, Landing_LH=LANDING).summary()
    assert "Warehouse/Weaver (catalogue, emptied as a named target)" in text
    assert "are not changed" not in text
    only_items = _wipe_plan("Lakehouse/Landing_LH", action=PHYSICAL_ONLY)
    assert "These items' rows in Warehouse/Weaver are not changed." in (
        _dry_run(only_items, Landing_LH=LANDING).summary()
    )


@weaver_test()
def test_an_executed_wipe_never_reads_as_a_plan():
    plan = _wipe_plan("Lakehouse/Landing_LH")
    executed = WipeResult(
        workspace="Analytics",
        items=(WipeItemResult(target="Lakehouse/Landing_LH", outcome=EMPTIED),),
        plan=plan,
    )
    for text in (str(executed), executed.summary()):
        assert text == repr(executed)
        assert "dry run" not in text and "Nothing was changed." not in text
    # Without a plan it still prints, rather than refusing.
    assert str(WipeResult(workspace="Analytics")) == repr(
        WipeResult(workspace="Analytics")
    )


# --- unbind -------------------------------------------------------------------


def _unbind_plan(*targets, prune_log=False, present=None, **rows):
    from weaver.operations.unbind import UnbindPlan

    selected = tuple(WipeTarget.parse(value) for value in targets)
    history = {"Log": 2, "LoadStatistic": 1}
    current = {"Bookmark": 1, "LoadStatus": 1, "TestStatus": 0}
    return UnbindPlan(
        workspace=WORKSPACE,
        catalogue="Warehouse/Weaver",
        targets=selected,
        installed={
            str(target): (f"{target.item_type}/{target.physical_name[:-4]}",)
            for target in selected
        },
        present=frozenset(
            str(t) for t in selected if present is None or str(t) in present
        ),
        prune_log=prune_log,
        runtime_rows={**current, **(history if prune_log else {})},
        history_rows={} if prune_log else history,
    )


@weaver_test()
def test_an_unbind_keeps_the_item_and_its_history():
    from weaver.operations.unbind import UnbindResult

    text = UnbindResult(plan=_unbind_plan("Lakehouse/Sales_Dev"), dry_run=True)

    assert text.summary() == "\n".join(
        [
            "Unbind plan (dry run) — Workspace Analytics",
            "",
            "Lakehouse/Sales → Sales_Dev (still in Fabric)",
            "  Drop, definition only",
            "    its rows in Warehouse/Weaver",
            "  Drop, run state",
            "    1 load progress record, the next load starts from scratch",
            "    1 load status",
            "  Keep",
            "    the Lakehouse and all its data; it is no longer declared",
            "    2 log entries, --prune-log removes them",
            "    1 load statistic, --prune-log removes them",
            "",
            "Only rows in Warehouse/Weaver change; the items themselves are not "
            "touched.",
            "",
            "Run weaver unbind without --dry-run to unbind these items; "
            "--yes skips the confirmation for an item still in Fabric.",
            *CLOSING,
        ]
    )
    assert str(text) == text.summary()


@weaver_test()
def test_an_executed_unbind_never_reads_as_a_plan():
    from weaver.operations.unbind import UnbindResult

    executed = UnbindResult(
        plan=_unbind_plan("Lakehouse/Sales_Dev"), logical_items=("Lakehouse/Sales",)
    )
    for text in (str(executed), executed.summary()):
        assert text == repr(executed)
        assert "dry run" not in text and "Nothing was changed." not in text


@weaver_test()
def test_pruning_the_log_moves_the_history_to_data_lost():
    from weaver.operations.unbind import unbind_frame

    lines = render_plan(
        unbind_frame(_unbind_plan("Lakehouse/Sales_Dev", prune_log=True))
    ).splitlines()

    at = lines.index("  Drop, data lost")
    assert lines[at + 1 : at + 3] == ["    2 log entries", "    1 load statistic"]
    assert "--prune-log removes them" not in "\n".join(lines)


@weaver_test()
def test_several_unbound_items_put_the_row_counts_under_the_catalogue():
    from weaver.operations.unbind import unbind_frame

    text = render_plan(
        unbind_frame(
            _unbind_plan(
                "Lakehouse/Sales_Dev",
                "SemanticModel/Model_Dev",
                present={"Lakehouse/Sales_Dev"},
            )
        )
    )

    assert "SemanticModel/Model → Model_Dev (not in Fabric)\n" in text
    assert (
        "Warehouse/Weaver (catalogue, kept)\n  Drop, run state\n"
        "    1 load progress record, the next load starts from scratch\n"
        "    1 load status\n  Keep\n    2 log entries, --prune-log removes them"
    ) in text
    assert "its log entries and load statistics (--prune-log removes them)" in text
    assert not shouted(text)
    assert "claim" not in text and "Forget" not in text


# --- mirror -------------------------------------------------------------------


def _resolved_mirror():
    from dataclasses import replace

    from weaver.catalogue.borrow import Borrowed
    from weaver.declaration.model import ObjectId, WeaverDocumentId, WeaverItemId
    from weaver.operations.mirror import MirrorItem, MirrorPlan, ResolvedMirror
    from weaver.workspaces import CatalogueRef

    lake = WeaverItemId.parse("Lakehouse/Sales")

    def relation(schema, name, declared, *, files=False):
        return Borrowed(
            WeaverDocumentId(lake, ObjectId(schema, name), is_files=files),
            declared=declared,
            physical=declared,
        )

    workspace = replace(
        given_workspace(workspace="Analytics", catalogue="Warehouse/Weaver_Dev"),
        mirror=CatalogueRef(workspace=None, name="Weaver"),
    )
    plan = MirrorPlan(
        workspace=workspace,
        source=CatalogueRef(workspace=None, name="Weaver"),
        destination=CatalogueRef(workspace=None, name="Weaver_Dev"),
        items=("Lakehouse/Sales",),
    )
    return ResolvedMirror(
        plan=plan,
        items=(
            MirrorItem(
                item=lake,
                source_target="Sales",
                destination="Sales_Dev",
                relations=(
                    relation("Sales", "Orders", "table"),
                    relation("Sales", "Customers", "table"),
                    relation("Sales", "Incoming", "folder", files=True),
                    relation("Sales", "Summary", "view"),
                ),
                shortcuts=("recorded",),
            ),
        ),
    )


@weaver_test()
def test_a_mirror_dry_run_says_each_destination_is_emptied_first(monkeypatch):
    from weaver.operations.mirror import MirrorPreview, mirror
    from weaver.sessions.testing import TestSession

    for mutating in ("execute_mutation", "sql_executor", "store"):
        monkeypatch.setattr(
            TestSession,
            mutating,
            lambda *_a, **_k: pytest.fail("a mirror dry run reached Fabric"),
        )
    monkeypatch.setattr(
        "weaver.mirror_plan.mirror_mutation_plan",
        lambda *_a, **_k: pytest.fail("a mirror dry run planned its writes"),
    )

    preview = mirror(plan=_resolved_mirror(), dry_run=True, session=TestSession())

    assert isinstance(preview, MirrorPreview)
    assert preview.summary() == "\n".join(
        [
            "Mirror plan (dry run) — Workspace Analytics",
            "",
            "Warehouse/Weaver_Dev (catalogue)",
            "  Drop, data lost",
            "    everything in it, emptied first, with its load and test history",
            "  Create",
            "    every item's rows, copied from Warehouse/Weaver, with their load "
            "progress, load and test status",
            "  Keep",
            "    Warehouse/Weaver, only read; its load and test history is not copied",
            "",
            "Lakehouse/Sales → Sales_Dev",
            "  Drop, data lost",
            "    everything in Sales_Dev, emptied first",
            "  Borrow from the source",
            "    2 tables, as shortcuts to Sales",
            "    1 folder, as shortcuts to Sales",
            "    1 view, as views over Sales",
            "    1 shortcut, to other items, recreated",
            "  Keep",
            "    Lakehouse/Sales, which is only read",
            "",
            "Run weaver mirror without --dry-run to mirror; --yes skips the "
            "confirmation.",
            *CLOSING,
        ]
    )
    assert not shouted(preview.summary())
    mapping = preview.to_mapping()
    assert mapping["dry_run"] is True
    assert mapping["items"][0]["relations"][0].startswith("Lakehouse/Sales")


@weaver_test()
def test_the_confirmation_preview_is_the_same_frame_without_the_dry_run_lines():
    from weaver.operations.mirror import MirrorPreview

    resolved = _resolved_mirror()
    preview = resolved.describe()
    dry_run = MirrorPreview(resolved).summary()

    assert preview.splitlines()[0] == "Mirror plan — Workspace Analytics"
    assert (
        preview.splitlines()[1:] == dry_run.splitlines()[1 : len(preview.splitlines())]
    )
    for line in CLOSING:
        assert line not in preview


@weaver_test()
def test_wipe_and_unbind_confirmations_are_the_dry_run_frame_as_a_preview():
    from weaver.operations.unbind import UnbindResult

    wiped = _dry_run(
        _wipe_plan("Lakehouse/Landing_LH", "Warehouse/Weaver"), Landing_LH=LANDING
    )
    unbound = UnbindResult(plan=_unbind_plan("Lakehouse/Sales_Dev"), dry_run=True)

    for preview, summary, title in (
        (wiped.preview(), wiped.summary(), "Wipe plan — Workspace Analytics"),
        (
            unbound.plan.describe(),
            unbound.summary(),
            "Unbind plan — Workspace Analytics",
        ),
    ):
        lines = preview.splitlines()
        assert lines[0] == title
        assert lines[1:] == summary.splitlines()[1 : len(lines)]
        for closing in CLOSING:
            assert closing not in preview
        assert "without --dry-run" not in preview
