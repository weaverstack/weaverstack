"""How ``rebuild`` and ``no_impact`` names reach objects when names collide.

One estate holds ``Sales.Order`` four times: a table and a Folder in the
Lakehouse Sales, a table in the Lakehouse Archive (protected) and a table in
the Warehouse Reporting. ``Sales.OrderView`` is a Spark view in Sales and a
view in Reporting. Reporting reads Sales through a pointer, so impact crosses
items.

A name is the full identity (``Lakehouse/Sales/Tables/Sales.Order``), or a
shorter ``Tables/Schema.Object``, ``Files/Schema.Object`` or ``Schema.Object``
where that names one object. A ``lib/`` helper is named by its path,
``lib/helpers.py``, or with its item. A shorter name that names more than one, in one
item or across items, is refused before any work, so a name never reaches
further than the person writing it can see. A pattern over full names reaches
every object it matches.

Every case runs a real Build through the public API and again through the
command line, over the same settled estate, through the real planner and
executor (:mod:`support.build_lifecycle`). It asserts what the estate holds
afterwards, object by object, what the command line printed for each item, and
that the next ordinary Build plans nothing. Expectations are written by hand.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field

import pytest
from support.build_lifecycle import Lifecycle, is_sentinel
from support.weaver_test import weaver_test
from test_build_impact_lifecycle_cycle import (
    folder,
    python_table,
    spark_view,
    warehouse_table,
    warehouse_view,
)

SALES = "Lakehouse/Sales"
ARCHIVE = "Lakehouse/Archive"
REPORTING = "Warehouse/Reporting"
TARGETS = {SALES: "Sales_LH", ARCHIVE: "Archive_LH", REPORTING: "Reporting_WH"}


@dataclass(frozen=True)
class Node:
    identity: str
    target: str
    area: str
    name: str
    path: str
    write: object
    data: bool = True


def _node(item, area, name, path, write, *, data=True):
    if item == REPORTING:
        identity = f"{item}/{name}"
    else:
        identity = f"{item}/{'Files' if area == 'folders' else 'Tables'}/{name}"
    return Node(identity, TARGETS[item], area, name, f"{item}/{path}", write, data)


NODES = {
    "SalesOrder": _node(
        SALES,
        "tables",
        "Sales.Order",
        "Tables/Sales__Order.py",
        lambda changed: python_table("Sales.Order", changed=changed),
    ),
    "SalesDrop": _node(
        SALES,
        "folders",
        "Sales.Order",
        "Files/Sales__Order.py",
        lambda changed: folder("Sales.Order", changed=changed),
    ),
    "SalesLine": _node(
        SALES,
        "tables",
        "Sales.OrderLine",
        "Tables/Sales__OrderLine.py",
        lambda changed: python_table(
            "Sales.OrderLine", ["Sales.Order"], changed=changed
        ),
    ),
    "SalesView": _node(
        SALES,
        "views",
        "Sales.OrderView",
        "Tables/Sales.OrderView.sql",
        lambda changed: spark_view("Sales.OrderView", "Sales.Order", changed=changed),
        data=False,
    ),
    "Seed": _node(
        SALES,
        "tables",
        "Sales.Seed",
        "Tables/Sales__Seed.py",
        lambda changed: python_table("Sales.Seed", changed=changed),
    ),
    "ArchiveOrder": _node(
        ARCHIVE,
        "tables",
        "Sales.Order",
        "Tables/Sales__Order.py",
        lambda changed: python_table("Sales.Order", protected=True, changed=changed),
    ),
    "Src": _node(
        REPORTING,
        "views",
        "Sales.Src",
        "shortcuts.yml",
        lambda changed: (
            f"logical:\n  {REPORTING}/Sales.Src: {SALES}/Tables/Sales.Seed\n"
        ),
        data=False,
    ),
    "WOrder": _node(
        REPORTING,
        "tables",
        "Sales.Order",
        "Sales.Order.sql",
        lambda changed: warehouse_table("Sales.Order", "Sales.Src", changed=changed),
    ),
    "WView": _node(
        REPORTING,
        "views",
        "Sales.OrderView",
        "Sales.OrderView.sql",
        lambda changed: warehouse_view(
            "Sales.OrderView", "Sales.Order", changed=changed
        ),
        data=False,
    ),
}

#: A helper module beside the Sales tables, named by its path in the item.
HELPER = f"{SALES}/lib/helpers.py"


def project(changed=()) -> dict[str, str]:
    files = {
        f"{item}/schemas/Sales.yml": "Schema ID: Sales\nDescription: Sales.\n"
        for item in TARGETS
    }
    files[HELPER] = "def tidy(value):\n    return value\n"
    for short, node in NODES.items():
        files[node.path] = node.write(short in changed)
    return files


@pytest.fixture(scope="module")
def settled(tmp_path_factory):
    monkeypatch = pytest.MonkeyPatch()
    try:
        life = Lifecycle(
            tmp_path_factory.mktemp("settled") / "repo",
            project(),
            monkeypatch,
            targets=TARGETS,
        )
        first = life.build()
        assert first.error is None and first.result.succeeded, first.error
        life.load()
        return copy.deepcopy((life.rows, life.physical, life.contents))
    finally:
        monkeypatch.undo()


def fresh(settled, tmp_path, monkeypatch, changed=()) -> Lifecycle:
    estate = Lifecycle(
        tmp_path / "repo", project(changed), monkeypatch, targets=TARGETS
    )
    estate.rows, estate.physical, estate.contents = copy.deepcopy(settled)
    return estate


# --- the cases ---------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    """One Build: its items, names and changes, and what it must do."""

    id: str
    rebuild: tuple[str, ...] = ()
    no_impact: tuple[str, ...] = ()
    items: tuple[str, ...] | None = None
    changed: tuple[str, ...] = ()
    #: Objects that lose their data and are certified again.
    rebuilt: tuple[str, ...] = ()
    #: Pointers re-dated in place.
    refreshed: tuple[str, ...] = ()
    #: Whose build date moves, when not every rebuilt and refreshed object's:
    #: ``rebuild`` with ``no_impact`` keeps it.
    dated: tuple[str, ...] | None = None
    #: Fragments of the refusal; a refused Build touches nothing.
    refused: tuple[str, ...] = ()
    #: The Prohibit rebuild objects the Build asks to override.
    asks: tuple[str, ...] = ()
    #: Per item, the counts the command line prints. An item left out prints
    #: "up to date". A changed Python document counts twice under "changed",
    #: selected for build and removal: once itself, once its runtime module.
    printed: dict = field(default_factory=dict)


SALES_ORDER_READERS = ("SalesLine", "SalesView")

CASES = [
    # --- one short name, several objects: refused --------------------------
    Case(
        "bare-name-in-three-items-and-two-areas",
        rebuild=("Sales.Order",),
        refused=(
            "--rebuild 'Sales.Order' names more than one object",
            "Lakehouse/Archive/Tables/Sales.Order",
            "Lakehouse/Sales/Tables/Sales.Order",
            "Files/Sales.Order",
            "Warehouse/Reporting/Sales.Order",
        ),
    ),
    Case(
        "bare-name-ignores-case-and-is-still-refused",
        rebuild=("sales.ORDER",),
        refused=("names more than one object",),
    ),
    Case(
        "area-name-in-two-lakehouses",
        rebuild=("Tables/Sales.Order",),
        refused=(
            "Lakehouse/Archive/Tables/Sales.Order, Lakehouse/Sales/Tables/Sales.Order",
        ),
    ),
    Case(
        "view-name-in-a-lakehouse-and-a-warehouse",
        rebuild=("Sales.OrderView",),
        refused=("Tables/Sales.OrderView", "Warehouse/Reporting/Sales.OrderView"),
    ),
    Case(
        "short-pattern-reaching-two-items",
        rebuild=(r"Tables/Sales\.Ord.*",),
        refused=("Lakehouse/Archive/Tables/Sales.Order",),
    ),
    Case(
        "alternation-with-one-ambiguous-branch",
        rebuild=("Sales.Seed|Sales.Order",),
        refused=("names more than one object",),
    ),
    Case(
        "ambiguous-no-impact",
        changed=("Seed",),
        no_impact=("Sales.Order",),
        refused=("--no-impact 'Sales.Order' names more than one object",),
    ),
    # --- names that name nothing: refused ------------------------------------
    Case(
        "file-path-is-not-a-name",
        rebuild=("Lakehouse/Sales/Tables/Sales__Order.py",),
        refused=("no object in the selected items matches",),
    ),
    Case(
        "helper-module-file-name-is-not-a-name",
        no_impact=("helpers.py",),
        refused=("no object in the selected items matches --no-impact",),
    ),
    Case(
        "physical-item-name-is-not-a-name",
        rebuild=("Sales_LH/Tables/Sales.Order",),
        refused=("no object in the selected items matches",),
    ),
    Case(
        "full-name-outside-the-selected-items",
        items=(SALES,),
        rebuild=("Warehouse/Reporting/Sales.Order",),
        refused=("no object in the selected items matches",),
    ),
    Case(
        "one-name-of-two-matches-nothing",
        rebuild=("Files/Sales.Order", "Sales.Nothing"),
        refused=("'Sales.Nothing'",),
    ),
    # --- full names: exactly one object ---------------------------------------
    Case(
        "full-name-lakehouse-table",
        rebuild=("Lakehouse/Sales/Tables/Sales.Order",),
        rebuilt=("SalesOrder", *SALES_ORDER_READERS),
        printed={
            SALES: {"rebuild requested": 1, "dependency impacts": 2},
        },
    ),
    Case(
        "full-name-ignores-case",
        rebuild=("lakehouse/sales/TABLES/sales.order",),
        rebuilt=("SalesOrder", *SALES_ORDER_READERS),
        printed={SALES: {"rebuild requested": 1, "dependency impacts": 2}},
    ),
    Case(
        "full-name-lakehouse-folder",
        rebuild=("Lakehouse/Sales/Files/Sales.Order",),
        rebuilt=("SalesDrop",),
        printed={SALES: {"rebuild requested": 1}},
    ),
    Case(
        "full-name-warehouse-table",
        rebuild=("Warehouse/Reporting/Sales.Order",),
        rebuilt=("WOrder", "WView"),
        printed={REPORTING: {"rebuild requested": 1, "dependency impacts": 1}},
    ),
    Case(
        "full-name-protected-in-another-lakehouse",
        rebuild=("Lakehouse/Archive/Tables/Sales.Order",),
        rebuilt=("ArchiveOrder",),
        asks=("Lakehouse/Archive/Tables/Sales.Order",),
        printed={ARCHIVE: {"rebuild requested": 1, "Prohibit rebuild overridden": 1}},
    ),
    Case(
        "full-name-given-twice-in-two-spellings",
        rebuild=(
            "Lakehouse/Sales/Tables/Sales.Order",
            "LAKEHOUSE/SALES/TABLES/SALES.ORDER",
        ),
        rebuilt=("SalesOrder", *SALES_ORDER_READERS),
        printed={SALES: {"rebuild requested": 1, "dependency impacts": 2}},
    ),
    # --- short names that name one object --------------------------------------
    Case(
        "area-name-unique-to-one-folder",
        rebuild=("Files/Sales.Order",),
        rebuilt=("SalesDrop",),
        printed={SALES: {"rebuild requested": 1}},
    ),
    Case(
        "bare-name-unique-in-the-selected-item",
        items=(REPORTING,),
        rebuild=("Sales.Order",),
        rebuilt=("WOrder", "WView"),
        printed={REPORTING: {"rebuild requested": 1, "dependency impacts": 1}},
    ),
    Case(
        "bare-name-crossing-items-by-impact",
        rebuild=("Sales.Seed",),
        rebuilt=("Seed", "WOrder", "WView"),
        refreshed=("Src",),
        printed={
            SALES: {"rebuild requested": 1},
            REPORTING: {"dependency impacts": 3},
        },
    ),
    Case(
        "short-and-full-names-together",
        rebuild=("Files/Sales.Order", "Warehouse/Reporting/Sales.Order"),
        rebuilt=("SalesDrop", "WOrder", "WView"),
        printed={
            SALES: {"rebuild requested": 1},
            REPORTING: {"rebuild requested": 1, "dependency impacts": 1},
        },
    ),
    # --- patterns over full names: every match, on purpose ------------------------
    Case(
        "pattern-over-full-names-in-both-lakehouses",
        rebuild=(r"Lakehouse/\w+/Tables/Sales\.Order",),
        rebuilt=("SalesOrder", "ArchiveOrder", *SALES_ORDER_READERS),
        asks=("Lakehouse/Archive/Tables/Sales.Order",),
        printed={
            SALES: {"rebuild requested": 1, "dependency impacts": 2},
            ARCHIVE: {"rebuild requested": 1, "Prohibit rebuild overridden": 1},
        },
    ),
    Case(
        "pattern-over-every-sales-order",
        rebuild=(r".*/Sales\.Order",),
        rebuilt=(
            "SalesOrder",
            "SalesDrop",
            "ArchiveOrder",
            "WOrder",
            "WView",
            *SALES_ORDER_READERS,
        ),
        asks=("Lakehouse/Archive/Tables/Sales.Order",),
        printed={
            SALES: {"rebuild requested": 2, "dependency impacts": 2},
            ARCHIVE: {"rebuild requested": 1, "Prohibit rebuild overridden": 1},
            REPORTING: {"rebuild requested": 1, "dependency impacts": 1},
        },
    ),
    # --- a helper is named by its path, or with its item ------------------------
    Case(
        "helper-path-no-impact-on-an-unchanged-helper",
        no_impact=(r"lib/helpers\.py",),
    ),
    Case(
        "helper-full-name-no-impact-on-an-unchanged-helper",
        no_impact=(r"Lakehouse/Sales/lib/helpers\.py",),
    ),
    # --- no_impact names: they set aside only the named object's own change -------
    Case(
        "full-name-no-impact-in-another-item",
        changed=("Seed",),
        no_impact=("Warehouse/Reporting/Sales.Order",),
        rebuilt=("Seed", "WOrder", "WView"),
        refreshed=("Src",),
        printed={SALES: {"changed": 2}, REPORTING: {"dependency impacts": 3}},
    ),
    Case(
        "short-name-no-impact-unique-in-its-item",
        changed=("SalesOrder",),
        no_impact=("Tables/Sales.OrderLine",),
        rebuilt=("SalesOrder", *SALES_ORDER_READERS),
        printed={SALES: {"changed": 2, "dependency impacts": 2}},
    ),
    Case(
        "rebuild-and-no-impact-on-one-object-by-two-spellings",
        rebuild=("Files/Sales.Order", "Lakehouse/Sales/Tables/Sales.Order"),
        no_impact=("lakehouse/sales/tables/sales.order",),
        rebuilt=("SalesDrop", "SalesOrder"),
        dated=("SalesDrop",),
        printed={SALES: {"rebuild requested": 2}},
    ),
    Case(
        "no-impact-on-an-object-impact-never-reaches",
        rebuild=("Lakehouse/Sales/Tables/Sales.Order",),
        no_impact=("Lakehouse/Archive/Tables/Sales.Order",),
        rebuilt=("SalesOrder", *SALES_ORDER_READERS),
        printed={SALES: {"rebuild requested": 1, "dependency impacts": 2}},
    ),
    Case(
        "pattern-no-impact-over-full-names",
        changed=("Seed",),
        no_impact=(r"Warehouse/Reporting/Sales\.Order.*",),
        rebuilt=("Seed", "WOrder", "WView"),
        refreshed=("Src",),
        printed={SALES: {"changed": 2}, REPORTING: {"dependency impacts": 3}},
    ),
]


def selection_file(tmp_path, case: Case) -> str:
    lines = []
    for kind, names in (("rebuild", case.rebuild), ("no_impact", case.no_impact)):
        if names:
            lines.append(f"{kind}:")
            lines.extend(f"  - '{name}'" for name in names)
    path = tmp_path / "selection.yml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


# --- what each case asserts --------------------------------------------------------


def snapshot(life) -> dict:
    return {
        short: (
            copy.deepcopy(life.registered(node.identity)),
            life.status(node.identity),
            life.content(node.target, node.area, node.name),
        )
        for short, node in NODES.items()
    }


def assert_untouched(life, before, step) -> None:
    assert snapshot(life) == before
    assert not step.calls, step.calls


def assert_outcome(life, before, step, case: Case) -> None:
    assert step.error is None, step.error
    assert step.result.succeeded, step.statuses
    for short, node in NODES.items():
        registry, status, content = before[short]
        row = life.registered(node.identity)
        assert row is not None, f"{short} is no longer certified"
        if short in case.rebuilt or short in case.refreshed:
            dated = (
                (*case.rebuilt, *case.refreshed) if case.dated is None else case.dated
            )
            moved = row["build_datetime"] != registry["build_datetime"]
            assert moved == (short in dated), short
            if node.data:
                assert life.content(node.target, node.area, node.name) == "empty", short
                result, bookmark = life.status(node.identity)
                assert result == "pending", short
                assert is_sentinel(bookmark), short
        else:
            assert row == registry, f"{short} was re-certified"
            assert life.status(node.identity) == status, short
            assert life.content(node.target, node.area, node.name) == content, short


def assert_settled(life) -> None:
    step = life.build(dry_run=True)
    assert step.error is None, step.error
    built = {str(identity) for identity in step.selection.selected_for_build}
    authored = {node.identity for node in NODES.values()}
    assert not built & authored, sorted(built & authored)


def printed_counts(lines: list[str]) -> dict[str, dict[str, int]]:
    """The Install selection block a console prints, as counts per item."""

    start = lines.index("Install selection")
    counts: dict[str, dict[str, int]] = {}
    current = None
    for line in lines[start + 1 :]:
        if not line.startswith("  "):
            break
        if not line.startswith("    "):
            text = line.strip()
            up_to_date = text.endswith("up to date")
            current = re.sub(r"\s+up to date$", "", text)
            counts[current] = {}
            assert up_to_date or line == f"  {current}", line
            continue
        label, count = re.fullmatch(r"    (\S.*?)\s{2,}(\d+)", line).groups()
        counts[current][label] = int(count)
    return counts


def assert_printed(step, case: Case) -> None:
    counts = printed_counts(step.reported)
    shown = {
        item: counts.pop(item)
        for item in list(counts)
        if not item.startswith("Catalogue ")
    }
    assert set(shown) == set(case.items or TARGETS), step.reported
    for item, printed in shown.items():
        expected = dict(case.printed.get(item, {}))
        work = sum(
            short in (*case.rebuilt, *case.refreshed)
            for short, node in NODES.items()
            if node.identity.startswith(f"{item}/")
        )
        modules = sum(
            short in case.changed and node.path.endswith(".py")
            for short, node in NODES.items()
            if node.identity.startswith(f"{item}/")
        )
        work += modules
        if work:
            expected["selected for build"] = work
        # A rebuild drops the object and creates it again.
        dropped = sum(
            short in case.rebuilt
            for short, node in NODES.items()
            if node.identity.startswith(f"{item}/")
        )
        dropped += modules
        if dropped:
            expected["selected for removal"] = dropped
        assert printed == expected, (item, step.reported)


def arguments(case: Case) -> list[str]:
    found = []
    for name in case.rebuild:
        found += ["--rebuild", name]
    for name in case.no_impact:
        found += ["--no-impact", name]
    return found


# --- the matrix ---------------------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.id)
@pytest.mark.parametrize("route", ["api", "cli", "selection"])
def test_a_name_reaches_exactly_the_objects_it_names(
    settled, tmp_path, monkeypatch, case, route
):
    life = fresh(settled, tmp_path, monkeypatch, case.changed)
    before = snapshot(life)
    if route == "api":
        step = life.build(
            items=case.items,
            rebuild=list(case.rebuild),
            no_impact=list(case.no_impact),
        )
    elif route == "cli":
        step = life.build(items=case.items, cli=[*arguments(case), "--yes"])
    else:
        step = life.build(
            items=case.items,
            cli=["--build-selection", selection_file(tmp_path, case), "--yes"],
        )

    if case.refused:
        if route == "api":
            assert step.error is not None
            said = str(step.error)
        else:
            assert step.cli["code"] != 0, step.cli
            said = step.cli["stderr"] + step.cli["stdout"]
        # A build selection's entry is named for the file, not the flag.
        said = said.replace("rebuild in build selection", "--rebuild")
        said = said.replace("no_impact in build selection", "--no-impact")
        for fragment in case.refused:
            assert fragment in said, (fragment, said)
        assert_untouched(life, before, step)
        return

    assert_outcome(life, before, step, case)
    assert_printed(step, case)
    if route != "api":
        assert step.cli["code"] == 0, step.cli
    assert_settled(life)


@weaver_test()
@pytest.mark.parametrize(
    "case", [case for case in CASES if not case.refused], ids=lambda case: case.id
)
def test_the_dry_run_names_what_the_build_then_does(
    settled, tmp_path, monkeypatch, case
):
    from weaver.dry_run import DROPPED_DATA, UPDATED

    life = fresh(settled, tmp_path, monkeypatch, case.changed)
    preview = life.build(
        dry_run=True,
        items=case.items,
        rebuild=list(case.rebuild),
        no_impact=list(case.no_impact),
    )
    assert preview.error is None, preview.error
    targets = {
        target.id: f"{target.logical_item_type}/{target.logical_item_name}"
        for target in preview.result.preview.plan.targets
        if target.logical_item_type
    }
    acted = {
        (targets[effect.target_id], effect.name)
        for effect in preview.result.preview.effects
        if effect.consequence in (DROPPED_DATA, UPDATED) and effect.target_id in targets
    }
    expected = {
        ("/".join(node.identity.split("/")[:2]), node.name)
        for short, node in NODES.items()
        if short in (*case.rebuilt, *case.refreshed)
    }
    assert acted == expected


@weaver_test()
@pytest.mark.parametrize(
    "case", [case for case in CASES if not case.refused], ids=lambda case: case.id
)
def test_only_the_named_protected_objects_are_asked_for(
    settled, tmp_path, monkeypatch, case
):
    life = fresh(settled, tmp_path, monkeypatch, case.changed)
    asked = []
    step = life.build(
        items=case.items,
        rebuild=list(case.rebuild),
        no_impact=list(case.no_impact),
        confirm=lambda objects: asked.append(tuple(map(str, objects))) or True,
    )
    assert step.error is None, step.error
    assert [set(one) for one in asked] == ([set(case.asks)] if case.asks else [])


@weaver_test()
def test_a_declined_override_by_full_name_changes_nothing(
    settled, tmp_path, monkeypatch
):
    life = fresh(settled, tmp_path, monkeypatch)
    before = snapshot(life)
    step = life.build(
        rebuild=[r"Lakehouse/\w+/Tables/Sales\.Order"], confirm=lambda objects: False
    )
    assert_untouched(life, before, step)
