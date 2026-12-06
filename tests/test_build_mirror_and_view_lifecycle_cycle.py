"""Mirrors follow production; a View or shortcut kept is rebuilt; refusals compare
only something declared.

Scenarios over the estate of :mod:`test_build_impact_lifecycle_cycle`, through
the public ``weaver.build``:

- a mirror whose data is kept is copied in and set to load, whatever the
  edit, unless its declared shape changes, which is refused (table 4);
- a View or shortcut named in ``no_impact`` and changed is rebuilt with its
  new definition, its date kept and its readers not impacted, and a later
  change to its new source reaches it and its readers; an unchanged object
  below a ``no_impact`` object is not touched;
- Builds narrowed to one item leave the next Build only what impact recorded;
- a Table kept with its data has its declared shape checked first, and an
  inferred one not at all (R6).

Expectations are written out by hand from the rules.
"""

from __future__ import annotations

import pytest
from support.weaver_test import weaver_test
from test_build_impact_lifecycle_cycle import (
    NODES,
    REPORTING,
    SALES,
    assert_outcome,
    assert_settled,
    change,
    folder,
    fresh,
    object_actions,
    settle,
    snapshot,
    spark_view,
)
from test_build_policy_lifecycle_cycle import borrow, describe, name


@pytest.fixture(scope="module")
def settled(tmp_path_factory):
    return settle(tmp_path_factory)


@pytest.fixture
def life(settled, tmp_path, monkeypatch):
    return fresh(settled, tmp_path, monkeypatch)


def shorts(identities) -> set[str]:
    found = {str(identity) for identity in identities}
    return {short for short, node in NODES.items() if node.identity in found}


def rebuilt(step, short) -> bool:
    """Its own action ran, or for a pointer, its item's shortcut stage."""

    return bool(object_actions(step, short)) or (
        NODES[short].pointer
        and any(call.startswith("shortcuts-") for call in step.calls)
    )


# --- a mirror under no_impact ----------------------------------------------------


def borrow_folder(life) -> None:
    """Record ``Raw.Drops`` as borrowed, as Mirror leaves a Folder."""

    from weaver.catalogue.tables import MIRROR
    from weaver.declaration.model import WeaverItemId

    node = NODES["Drops"]
    schema, object_name = node.name.split(".")
    life.rows.setdefault(WeaverItemId("Lakehouse", "Sales"), {}).setdefault(
        MIRROR.name, []
    ).append(
        {
            "item_type": "Lakehouse",
            "item_name": "Sales",
            "schema_name": f"Files/{schema}",
            "object_name": object_name,
            "source_workspace_name": "Source",
            "source_target_name": "Sales_Source",
            "source_schema_name": schema,
            "source_object_name": object_name,
            "physical_type": "folder",
        }
    )
    held = life.physical.setdefault(node.target, {})
    held.setdefault("shortcut_folders", set()).add(node.name)
    life.contents.pop((node.target, node.area, node.name.casefold()), None)


@weaver_test()
@pytest.mark.parametrize("edit", ["description", "file key"])
def test_a_kept_mirrored_folder_is_copied_in_and_set_to_load(life, edit):
    """Whatever the edit (R6), under ``no_rebuild`` and ``no_impact``: copied
    in with its Bookmark, set to load, its date kept, its module redeployed,
    and no longer borrowed."""

    borrow_folder(life)
    node = NODES["Drops"]
    if edit == "description":
        life.edit(
            node.path,
            node.write(False).replace("Description: A folder.", "Description: Ed."),
        )
    else:
        change(life, "Drops")
    before = snapshot(life)
    step = life.build(no_rebuild=[name("Drops")], no_impact=[name("Drops")])
    assert step.error is None and step.result.succeeded, step.error
    slug = node.identity.replace("/", "--")
    assert f"materialise-{slug}" in step.calls
    assert any(c.startswith("runtime-") and "Raw__Drops" in c for c in step.calls)
    assert life.content(node.target, "folders", node.name) == "copied"
    assert life.status(node.identity) == ("pending", before.status["Drops"][1])
    row = life.registered(node.identity)
    assert row["build_datetime"] == before.registry["Drops"]["build_datetime"]
    assert row["signature"] != before.registry["Drops"]["signature"]
    assert not life.table_rows("Mirror")
    assert_settled(life)


def lose_shortcut(life, short: str) -> None:
    """Remove ``short``'s shortcut, as a Build that failed after removing it
    leaves a mirror: still in ``_.Mirror``, with nothing installed."""

    node = NODES[short]
    held = life.physical[node.target]
    for area in (node.area, f"shortcut_{node.area}"):
        held.get(area, set()).discard(node.name)


@weaver_test()
@pytest.mark.parametrize("edited", [True, False], ids=["changed", "unchanged"])
def test_a_mirror_whose_shortcut_is_gone_is_still_a_mirror(life, edited):
    """Not new. A Prohibit rebuild Table and Folder whose documents changed are
    copied in. Unchanged, they are restored as main restores them: the
    Prohibit rebuild Table copied in, the unprotected Folder built fresh.
    Either way its Registry row went with its shortcut, so it counts as
    changed and its readers are impacted."""

    borrow(life, "Kept")
    borrow_folder(life)
    if edited:
        describe(life, "Kept")
        life.edit(
            NODES["Drops"].path,
            folder("Raw.Drops", protected=True).replace(
                "Description: A folder.", "Description: Revised."
            ),
        )
    for short in ("Kept", "Drops"):
        lose_shortcut(life, short)
    step = life.build(answer=False)
    assert not step.asked
    assert step.error is None and step.result.succeeded, step.error
    kept, drops = NODES["Kept"], NODES["Drops"]
    assert not shorts(step.selection.impact.new) & {"Kept", "Drops"}
    assert shorts(step.selection.materialised) == (
        {"Kept", "Drops"} if edited else {"Kept"}
    )
    assert life.content(kept.target, "tables", kept.name) == "copied"
    assert life.content(drops.target, "folders", drops.name) == (
        "copied" if edited else "empty"
    )
    assert life.status(kept.identity)[0] == "pending"
    assert not life.table_rows("Mirror")
    assert_settled(life)


@weaver_test()
def test_a_kept_mirror_whose_declared_key_changes_is_refused(life):
    """The shape checks apply to a mirror too, before any work."""

    borrow(life, "B")
    change(life, "B")
    before = snapshot(life)
    for dry_run in (True, False):
        step = life.build(dry_run=dry_run, no_rebuild=[name("B")])
        assert "cannot keep their data" in str(step.error), step.error
        assert "primary key Id becomes Key" in str(step.error)
    assert snapshot(life) == before
    assert life.table_rows("Mirror")


# --- a View or pointer under no_impact -------------------------------------------

#: Each one's readers in the estate, which no_impact keeps from impact.
VIEWS_AND_POINTERS = {
    "Recent": SALES,
    "WLive": REPORTING,
    "Portable": REPORTING,
}


@weaver_test()
@pytest.mark.parametrize("subject", list(VIEWS_AND_POINTERS))
def test_a_changed_view_or_pointer_in_a_narrowed_build_is_rebuilt_with_its_date(
    life, subject
):
    """Narrowed to its own item: rebuilt, its date kept, nothing else touched,
    and the next Build over every item plans nothing."""

    change(life, subject)
    before = snapshot(life)
    step = life.build(items=[VIEWS_AND_POINTERS[subject]], no_impact=[name(subject)])
    assert_outcome(life, before, step, rebuilt=(subject,), dated=())
    assert rebuilt(step, subject), step.calls
    assert_settled(life)


def rewire(life, subject) -> None:
    """Point ``subject`` at ``Sales.Solo``, which nothing read before."""

    node = NODES[subject]
    if subject == "Portable":
        change(life, "Portable")
    else:
        life.edit(node.path, spark_view("Sales.Recent", "Sales.Solo"))


#: What reads each rewired object, so a change to its new source reaches it.
REWIRED = {
    "Portable": {"WSum", "WLive", "WTail", "WGuard", "Echo", "Back"},
    "Recent": {"Digest"},
}


@weaver_test()
@pytest.mark.parametrize("subject", list(REWIRED))
def test_a_rewired_view_or_pointer_follows_its_new_source(life, subject):
    """Rebuilt under no_impact, so its record of what it reads is what is
    installed: a later change to the new source reaches it and its readers,
    and a change to the old one no longer does."""

    rewire(life, subject)
    before = snapshot(life)
    step = life.build(no_impact=[name(subject)])
    assert_outcome(life, before, step, rebuilt=(subject,), dated=())
    assert rebuilt(step, subject), step.calls
    assert_settled(life)

    old = "A" if subject == "Portable" else "Base"
    moved = life.build(dry_run=True, rebuild=[name(old)])
    assert moved.error is None, moved.error
    assert not shorts(moved.selection.selected_for_build) & {subject, *REWIRED[subject]}

    change(life, "Solo")
    reached = life.build()
    assert reached.error is None and reached.result.succeeded, reached.error
    assert {subject, *REWIRED[subject]} <= shorts(reached.selection.selected_for_build)
    assert {subject, *REWIRED[subject]} <= shorts(reached.selection.impact.impacted)


@weaver_test()
def test_a_pointer_repointed_at_a_newer_source_impacts_its_readers(life):
    """``Solo`` was rebuilt after ``Portable`` was built. Repointed at it under
    no_impact, ``Portable`` is older than its new source, so freshness makes it
    a root: its readers are impacted and its date moves."""

    first = life.build(rebuild=[name("Solo")])
    assert first.error is None and first.result.succeeded, first.error
    rewire(life, "Portable")
    step = life.build(no_impact=[name("Portable")])
    assert step.error is None and step.result.succeeded, step.error
    assert {"Portable", *REWIRED["Portable"]} <= shorts(step.selection.impact.impacted)
    assert "Portable" not in shorts(step.selection.impact.set_aside)
    assert_settled(life)


@weaver_test()
@pytest.mark.parametrize("table, below", [("Base", "Recent"), ("A", "Portable")])
def test_an_unchanged_view_or_pointer_below_a_no_impact_table_is_untouched(
    life, table, below
):
    """Nothing below a no_impact origin is reached: no View recreated, no
    shortcut refreshed."""

    node = NODES[table]
    life.edit(
        node.path,
        node.write(False).replace("Description: A table.", "Description: Ed."),
    )
    before = snapshot(life)
    step = life.build(no_rebuild=[name(table)], no_impact=[name(table)])
    assert_outcome(life, before, step, kept=(table,), dated=())
    assert not rebuilt(step, below), step.calls
    assert_settled(life)


# --- Builds narrowed to one item -------------------------------------------------


@weaver_test()
def test_a_reached_prohibit_rebuild_table_in_a_narrowed_build_settles(life):
    change(life, "P1")
    step = life.build(items=[SALES])
    assert step.error is None and step.result.succeeded, step.error
    assert shorts(step.selection.prohibited) == {"Guard"}
    assert shorts(step.selection.selected_for_drop) == {"P1", "P3"}
    life.load()
    assert_settled(life)


@weaver_test()
def test_a_narrowed_rebuild_reaches_the_other_item_in_the_next_build(life):
    """R3a: the impact recorded in Sales reaches Reporting's readers later."""

    first = life.build(items=[SALES], rebuild=[name("A")])
    assert first.error is None and first.result.succeeded, first.error
    assert shorts(first.selection.selected_for_drop) == {"A", "B", "C", "Back"}

    after = life.build()
    assert after.error is None and after.result.succeeded, after.error
    assert {"WSum", "WLive", "WTail"} <= shorts(after.selection.selected_for_drop)
    assert shorts(after.selection.prohibited) == {"WGuard"}
    assert "Portable" in shorts(after.selection.selected_for_build)
    life.load()
    assert_settled(life)


@weaver_test()
def test_no_impact_on_a_view_a_stale_pointer_reaches_does_not_hold_it(life):
    """Impact recorded by an earlier Build reaches the View, so it is rebuilt
    and its date moves; no_impact sets aside only its own change."""

    first = life.build(items=[SALES], rebuild=[name("A")])
    assert first.error is None and first.result.succeeded, first.error
    change(life, "WLive")
    before = snapshot(life)
    step = life.build(items=[REPORTING], no_impact=[name("WLive")])
    assert step.error is None and step.result.succeeded, step.error
    assert {"WSum", "WLive", "WTail"} <= shorts(step.selection.selected_for_drop)
    assert not step.selection.impact.set_aside
    assert (
        life.registered(NODES["WLive"].identity)["build_datetime"]
        != (before.registry["WLive"]["build_datetime"])
    )
    later = life.build()
    assert later.error is None and later.result.succeeded, later.error
    life.load()
    assert_settled(life)


# --- refusals compare only something declared (R6) ---------------------------------


@weaver_test()
@pytest.mark.parametrize("record", ["recorded", "no record"])
def test_an_inferred_shape_over_something_rebuilt_is_not_refused(life, record):
    """``WSum``'s columns are inferred from a query over ``Portable``, which this
    Build rebuilds. Weaver cannot tell what its edit does, so nothing compares
    its columns, and with no ``_.TableDictionary`` row nothing compares its key:
    it keeps its data, and a load shows any problem."""

    from weaver.catalogue.tables import TABLE_DICTIONARY

    if record == "no record":
        for tables in life.rows.values():
            if TABLE_DICTIONARY.name in tables:
                tables[TABLE_DICTIONARY.name] = [
                    row
                    for row in tables[TABLE_DICTIONARY.name]
                    if row.get("object_name") != "WSum"
                ]
    change(life, "WSum")
    before = snapshot(life)
    step = life.build(
        rebuild=[name("Portable")],
        no_rebuild=[name("WSum")],
        no_impact=[name("Portable"), name("WSum")],
    )
    assert_outcome(
        life, before, step, refreshed=("Portable",), kept=("WSum",), dated=()
    )
    assert not [call for call in step.calls if call.startswith("verify-")], step.calls


@weaver_test()
def test_a_declared_shape_is_checked_before_any_work(life):
    node = NODES["B"]
    life.edit(
        node.path,
        node.write(False).replace("Description: A table.", "Description: Ed."),
    )
    step = life.build(no_rebuild=[name("B")])
    assert step.error is None and step.result.succeeded, step.error
    assert [call for call in step.calls if call.startswith("verify-")] == [
        f"verify-{node.identity.replace('/', '--')}"
    ]


# --- a kept object declared another kind ----------------------------------------------


def redeclare(life, short: str, kind: str) -> None:
    """Declare ``short`` a View, keeping its Prohibit rebuild, or a pointer."""

    from test_build_impact_lifecycle_cycle import PROTECTED, echo, warehouse_view

    node = NODES[short]
    guard = "\nProhibit rebuild: true\n*/" if short in PROTECTED else "\n*/"
    read = {"Guard": "Sales.P1", "WGuard": "Sales.WSum", "B": "Sales.A"}[short]
    if kind == "pointer":
        life.edit(node.path, None)
        life.edit(
            f"{SALES}/shortcuts.py",
            echo() + f"\n{node.name.replace('.', '__')} = Shortcut(\n"
            '    shortcut_type="table",\n'
            '    target_type="logical",\n'
            f'    target="{REPORTING}/Sales.WSum",\n'
            ")\n",
        )
    elif node.target == "Reporting_WH":
        life.edit(node.path, warehouse_view(node.name, read).replace("\n*/", guard, 1))
    else:
        life.edit(node.path, None)
        life.edit(
            f"{SALES}/Tables/{node.name}.sql",
            spark_view(node.name, read).replace("\n*/", guard, 1),
        )


#: Kept, then declared another kind: (object, its new kind, directives, mirrored).
REDECLARED = {
    "Prohibit rebuild Table as a Spark View": ("Guard", "View", {}, False),
    "the same, under no_impact": (
        "Guard",
        "View",
        {"no_impact": ["Sales.Guard"]},
        False,
    ),
    "Prohibit rebuild Warehouse Table as a View": ("WGuard", "View", {}, False),
    "no_rebuild Table as a Spark View": (
        "B",
        "View",
        {"no_rebuild": ["Sales.B"]},
        False,
    ),
    "no_rebuild Table as a pointer": (
        "B",
        "pointer",
        {"no_rebuild": ["Sales.B"], "no_impact": ["Sales.B"]},
        False,
    ),
    "Prohibit rebuild mirror as a View": ("Guard", "View", {}, True),
}


@weaver_test()
@pytest.mark.parametrize("case", list(REDECLARED))
def test_a_kept_object_declared_another_kind_is_refused(life, case):
    """Its data would be kept under a definition that cannot hold it: refused
    before any work, nothing changed, naming rebuild. A mirror is judged by
    its Registry row, copied from production, so it is refused as
    production's would be (R4)."""

    short, kind, directives, mirrored = REDECLARED[case]
    if mirrored:
        borrow(life, short)
    redeclare(life, short, kind)
    before = snapshot(life)
    for dry_run in (True, False):
        step = life.build(dry_run=dry_run, **directives)
        message = str(step.error)
        assert "cannot keep their data" in message, message
        assert f"now declared a {kind}" in message, message
        assert NODES[short].identity in message, message
        assert "name it in rebuild" in message, message
        assert not step.calls, step.calls
    assert snapshot(life) == before


@weaver_test()
def test_a_protected_object_declared_another_kind_is_rebuilt_when_named(life):
    """rebuild resets it, asking first, and its readers with it."""

    redeclare(life, "Guard", "View")
    step = life.build(rebuild=[name("Guard")], answer=True)
    assert step.error is None and step.result.succeeded, step.error
    assert step.asked == [(NODES["Guard"].identity,)]
    assert shorts(step.selection.selected_for_drop) == {"Guard", "P3"}
    assert life.content(NODES["P3"].target, "tables", name("P3")) == "empty"


@weaver_test()
def test_an_object_nothing_keeps_declared_another_kind_is_rebuilt(life):
    redeclare(life, "B", "View")
    step = life.build(answer=False)
    assert step.error is None and step.result.succeeded, step.error
    assert not step.asked
    assert shorts(step.selection.selected_for_drop) == {"B", "C"}
