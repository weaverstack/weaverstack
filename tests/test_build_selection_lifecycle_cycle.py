"""Builds in sequence under ``rebuild``, ``no_rebuild``, ``no_impact`` and a
build selection.

The generated matrix in :mod:`test_build_impact_lifecycle_cycle` drives each
object alone. These cases drive the shapes, protections, confirmations and
build selections that need more than one object or more than one Build, over
the same estate, through the public ``weaver.build`` and the command line.
Expectations are written out by hand from the rules; nothing here asks the
planner what it would do.
"""

from __future__ import annotations

import json

import pytest
from support.build_lifecycle import is_sentinel
from support.weaver_test import weaver_test
from test_build_impact_lifecycle_cycle import (
    NODES,
    SALES,
    assert_outcome,
    assert_previewed,
    assert_settled,
    change,
    fresh,
    object_actions,
    settle,
    snapshot,
)


@pytest.fixture(scope="module")
def settled(tmp_path_factory):
    return settle(tmp_path_factory)


@pytest.fixture
def life(settled, tmp_path, monkeypatch):
    return fresh(settled, tmp_path, monkeypatch)


#: What ``A`` reaches: the objects rebuilt, the pointers refreshed, and the
#: Prohibit rebuild table kept.
A_REACH = ("B", "C", "WSum", "WLive", "WTail", "Back")
A_POINTERS = ("Portable", "Echo")
A_KEPT = ("WGuard",)


def name(short: str) -> str:
    return NODES[short].name


def names(*shorts: str) -> list[str]:
    return [name(short) for short in shorts]


def identity(short: str) -> str:
    return NODES[short].identity


def write_selection(tmp_path, text: str, filename: str = "selection.yml"):
    path = tmp_path / filename
    path.write_text(text, encoding="utf-8")
    return str(path)


def refused_before_work(step, *fragments: str) -> None:
    assert step.error is not None
    assert not step.calls, step.calls
    for fragment in fragments:
        assert fragment in str(step.error), (fragment, str(step.error))


# --- shapes -------------------------------------------------------------------


@weaver_test()
def test_no_impact_on_an_object_impact_reaches_does_not_stop_it(life):
    """``no_impact`` sets aside only its object's own change."""

    change(life, "Root")
    preview = life.build(dry_run=True, no_impact=[name("Left")])
    assert_previewed(
        preview,
        reasons={
            "Root": "changed",
            "Left": "impact from Sales.Root",
            "Right": "impact from",
            "Join": "impact from",
        },
    )
    before = snapshot(life)
    step = life.build(no_impact=[name("Left")])
    assert_outcome(life, before, step, rebuilt=("Root", "Left", "Right", "Join"))
    assert_settled(life)


@weaver_test()
def test_a_multi_match_rebuild_rebuilds_each_and_their_readers(life):
    before = snapshot(life)
    step = life.build(rebuild=[r"Sales\.(Left|Right)"])
    assert_outcome(life, before, step, rebuilt=("Left", "Right", "Join"))
    assert_settled(life)


@weaver_test()
def test_rebuild_and_no_impact_on_different_objects_combine(life):
    """``no_impact`` on objects ``A`` reaches sets aside nothing."""

    before = snapshot(life)
    step = life.build(rebuild=[name("A")], no_impact=[name("WSum"), name("B")])
    assert_outcome(
        life,
        before,
        step,
        rebuilt=("A", *A_REACH),
        refreshed=A_POINTERS,
        kept=A_KEPT,
    )
    assert_settled(life)


# --- each outcome, by each route ------------------------------------------------------


#: A property edit: the Registry signature moves, the physical shape does not.
def describe(life, short: str) -> None:
    node = NODES[short]
    life.edit(
        node.path,
        node.write(False).replace("Description: A table.", "Description: Edited."),
    )


def through(life, tmp_path, route: str, **directives):
    """One Build by flags, by a build selection, or by a bundle then installed."""

    if route == "flags":
        return life.build(**directives)
    path = write_selection(tmp_path, selection_text(**directives))
    if route == "selection":
        return life.build(build_selection=path)
    bundle = tmp_path / "bundle"
    written = life.build(
        build_selection=path, bundle_only=True, bundle_path=str(bundle)
    )
    assert written.error is None and not written.calls, written.error
    return life.install(bundle)


ROUTES = ("flags", "selection", "bundle")


@weaver_test()
@pytest.mark.parametrize("route", ROUTES)
def test_no_rebuild_and_no_impact_keep_the_data_and_the_date(life, tmp_path, route):
    """The ilovegov deploy: altered with its data kept and set to load, its
    readers not impacted, its build date kept; its properties move."""

    describe(life, "B")
    before = snapshot(life)
    step = through(
        life, tmp_path, route, no_rebuild=[r"Sales\.B"], no_impact=[r"Sales\.B"]
    )
    assert_outcome(life, before, step, kept=("B",), dated=())
    assert (
        life.registered(identity("B"))["signature"]
        != (before.registry["B"]["signature"])
    )
    assert_settled(life)


@weaver_test()
@pytest.mark.parametrize("directives", ["both", "no_impact"])
def test_a_build_narrowed_to_one_item_leaves_nothing_for_the_next(life, directives):
    """``A``'s date is kept, so Reporting's pointer onto it is not stale.

    Narrowed to Sales, the Build neither refreshes the pointer nor needs to:
    the next ordinary Build over every item plans nothing.
    """

    if directives == "both":
        options = {"rebuild": [name("A")], "no_impact": [name("A")]}
    else:
        describe(life, "A")
        options = {"no_impact": [name("A")]}
    before = snapshot(life)
    step = life.build(items=[SALES], **options)
    assert step.error is None and step.result.succeeded, step.error
    assert (
        life.registered(identity("A"))["build_datetime"]
        == (before.registry["A"]["build_datetime"])
    )
    assert_settled(life)


# --- what a rebuild or a no_impact may name --------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("option", ["rebuild", "no_rebuild", "no_impact"])
def test_a_pattern_that_names_nothing_is_refused_before_any_work(life, option):
    before = snapshot(life)
    step = life.build(**{option: [r"Sales\.Nothing"]})
    refused_before_work(step, "--" + option.replace("_", "-"), r"Sales\.Nothing")
    assert snapshot(life) == before


@weaver_test()
@pytest.mark.parametrize("route", ["flags", "selection"])
def test_rebuild_and_no_rebuild_on_one_object_are_refused(life, tmp_path, route):
    """One resets its data and the other keeps it: refused before any work."""

    change(life, "B")
    before = snapshot(life)
    step = through(
        life,
        tmp_path,
        route,
        rebuild=[r"Sales\.(A|B)"],
        no_rebuild=[r"Sales\.B"],
    )
    refused_before_work(step, "rebuild and no_rebuild both name", identity("B"))
    assert identity("A") not in str(step.error)
    assert snapshot(life) == before


@weaver_test()
@pytest.mark.parametrize(
    "directives",
    [
        {"rebuild": [r"Sales\.Nothing"]},
        {"rebuild": [r"Sales\.B"], "no_rebuild": [r"Sales\.B"]},
    ],
    ids=["names nothing", "rebuild and no_rebuild"],
)
def test_a_refused_directive_starts_nothing(life, monkeypatch, directives):
    """Refused before preflight, before Spark starts and before any Power BI
    item is created."""

    from support.build_lifecycle import CATALOGUE, WORKSPACE, Step

    import weaver
    import weaver.fabric.powerbi_items as powerbi
    import weaver.operations.build as operation
    from weaver.errors import BuildError

    session, _ = life._session(Step(result=None), None)
    started = []
    for owner, attribute in (
        (operation, "_preflight"),
        (session, "require_spark_home"),
        (powerbi, "create_powerbi_items"),
    ):
        monkeypatch.setattr(
            owner, attribute, lambda *_, _named=attribute, **__: started.append(_named)
        )

    def build(**options):
        return weaver.build(
            str(life.root),
            items=life.items,
            workspace=WORKSPACE,
            catalogue=CATALOGUE,
            session=session,
            **options,
        )

    with pytest.raises(BuildError):
        build(**directives)
    assert not started
    build(no_impact=[r"Sales\.B"])
    assert started[:3] == ["_preflight", "require_spark_home", "create_powerbi_items"]


@weaver_test()
@pytest.mark.parametrize("option", ["rebuild", "no_rebuild", "no_impact"])
def test_a_name_outside_the_selected_items_is_refused(life, option):
    step = life.build(items=[SALES], **{option: [name("WSum")]})
    refused_before_work(step, "no object in the selected items", "Sales.WSum")


@weaver_test()
def test_an_area_qualified_name_selects_the_folder(life):
    before = snapshot(life)
    step = life.build(rebuild=["Files/Raw.Drops"])
    assert_outcome(life, before, step, rebuilt=("Drops",))


# --- Prohibit rebuild ---------------------------------------------------------------


@weaver_test()
def test_a_changed_prohibit_rebuild_object_keeps_its_data(life):
    """Its new definition is certified over the data it holds (R5).

    Kept: Pending with its Bookmark, so the next load continues from it, and
    its date moves, so its reader is rebuilt.
    """

    describe(life, "Guard")
    preview = life.build(dry_run=True)
    assert_previewed(
        preview, reasons={"P3": "impact from"}, kept={"Guard": "Prohibit rebuild"}
    )
    before = snapshot(life)
    step = life.build()
    assert_outcome(life, before, step, rebuilt=("P3",), kept=("Guard",))
    assert step.dropped == {"Sales_LH:Sales.P3"}
    assert_settled(life)


@weaver_test()
def test_rebuild_overrides_prohibit_rebuild_once(life):
    preview = life.build(dry_run=True, rebuild=[name("Guard")])
    assert "Prohibit rebuild; --rebuild" in str(preview.result)
    before = snapshot(life)
    step = life.build(rebuild=[name("Guard")], answer=True)
    assert step.asked == [(identity("Guard"),)]
    assert_outcome(life, before, step, rebuilt=("Guard", "P3"))
    life.load()

    # Protected again: impact from its source keeps it and rebuilds its reader.
    change(life, "P1")
    before = snapshot(life)
    again = life.build(answer=False)
    assert not again.asked
    assert_outcome(life, before, again, rebuilt=("P1", "P3"), kept=("Guard",))


@weaver_test()
def test_rebuild_and_no_impact_on_one_protected_object_rebuild_it_alone(life):
    before = snapshot(life)
    step = life.build(rebuild=[name("Kept")], no_impact=[name("Kept")], answer=True)
    assert step.asked == [(identity("Kept"),)]
    assert_outcome(life, before, step, rebuilt=("Kept",), dated=())
    assert_settled(life)


@weaver_test()
def test_a_protected_warehouse_table_is_overridden_like_any_other(life):
    before = snapshot(life)
    step = life.build(rebuild=[name("WGuard")], answer=True)
    assert step.asked == [(identity("WGuard"),)]
    assert_outcome(life, before, step, rebuilt=("WGuard", "WTail"))


# --- a failed Build, retried with the same directives ---------------------------------
#
# A Build records its decisions before any physical work (round 11): what it
# drops loses its Registry row, and a kept object whose change goes further
# takes the new date. A kept object is never dropped, so it stays certified.


def module(short: str) -> str:
    """The action that installs ``short``'s load module."""

    return f"runtime-Lakehouse--Sales--file-_--Load--Tables--Sales__{short}.py"


def failed(step) -> bool:
    return step.error is not None or not step.result.succeeded


#: Kept, by each route: its directives, and whether its change goes further.
KEPT_RETRIED = {
    "Prohibit rebuild": ("Guard", {}, True),
    "Prohibit rebuild and no_impact": ("Guard", {"no_impact": ["Sales.Guard"]}, False),
    "no_rebuild and no_impact": (
        "B",
        {"no_rebuild": ["Sales.B"], "no_impact": ["Sales.B"]},
        False,
    ),
}


@weaver_test()
@pytest.mark.parametrize("failing", ["its load module", "publication"])
@pytest.mark.parametrize("case", list(KEPT_RETRIED))
def test_a_kept_object_stays_certified_through_a_failed_build(life, case, failing):
    """Table 1, rows 2 and 4. The failed Build leaves it certified with its old
    signature, its data and Bookmark untouched, and its date moved already if
    its change goes further, untouched if not. The retry redoes it, and the
    next Build plans nothing."""

    subject, directives, further = KEPT_RETRIED[case]
    node = NODES[subject]
    describe(life, subject)
    before = snapshot(life)
    action = module(subject) if failing == "its load module" else "publish-registry"
    first = life.build(fail=lambda called: called == action, **directives)
    assert failed(first)
    row = life.registered(node.identity)
    assert row["signature"] == before.registry[subject]["signature"]
    moved = row["build_datetime"] != before.registry[subject]["build_datetime"]
    assert moved == further
    assert life.content(node.target, node.area, node.name) == "loaded"
    assert life.status(node.identity)[1] == before.status[subject][1]

    retry = life.build(**directives)
    assert_outcome(
        life,
        before,
        retry,
        rebuilt=("P3",) if further else (),
        kept=(subject,),
        dated=(subject, "P3") if further else (),
    )
    assert_settled(life)


@weaver_test()
@pytest.mark.parametrize(
    "directives",
    [{"no_impact": ["Sales.A"]}, {"rebuild": ["Sales.A"], "no_impact": ["Sales.A"]}],
    ids=["no_impact", "rebuild and no_impact"],
)
def test_a_dropped_object_whose_build_fails_loses_its_kept_date(life, directives):
    """Accepted (round 11): dropped under no_impact, its row goes before work,
    so a Build failing after the drop loses its date. The retry is not refused
    and gives it a new date, and the next Build reaches its readers in other
    items. This errs towards rebuilding more."""

    describe(life, "A")
    a = NODES["A"].identity
    before = life.registered(a)["build_datetime"]
    first = life.build(fail=lambda called: called == module("A"), **directives)
    assert failed(first)
    assert life.registered(a) is None

    retry = life.build(**directives)
    assert retry.error is None and retry.result.succeeded, retry.error
    authored = {node.identity for node in NODES.values()}
    assert not authored & set(map(str, retry.selection.impact.impacted)) - {a}
    assert life.registered(a)["build_datetime"] != before
    after = life.build(dry_run=True)
    assert {str(found) for found in after.selection.impact.impacted} == {
        identity(short)
        for short in ("Portable", "WSum", "WLive", "WGuard", "WTail", "Echo", "Back")
    }


@weaver_test()
def test_a_kept_object_with_no_registry_row_is_kept_with_a_new_date(life):
    """Accepted (round 11): nothing refuses it, and with no previous date it
    gets a new one, even under no_impact."""

    from weaver.catalogue.tables import REGISTRY

    guard = NODES["Guard"].identity
    for tables in life.rows.values():
        tables[REGISTRY.name] = [
            row
            for row in tables.get(REGISTRY.name, ())
            if row["object_name"] != "Guard"
        ]
    describe(life, "Guard")
    before = snapshot(life)
    step = life.build(no_impact=[name("Guard")])
    assert step.error is None and step.result.succeeded, step.error
    assert {str(found) for found in step.selection.kept} == {guard}
    assert life.registered(guard)["build_datetime"]
    assert life.content(NODES["Guard"].target, "tables", name("Guard")) == "loaded"
    assert life.status(guard) == ("pending", before.status["Guard"][1])
    assert life.content(NODES["P3"].target, "tables", name("P3")) == "loaded"


@weaver_test()
def test_a_reached_kept_object_dates_its_readers_in_other_items_before_work(life):
    """R3a, recorded before work. ``P1``'s change reaches ``Guard``, which is
    kept, and Reporting reads ``Guard`` through a shortcut. Narrowed to Sales,
    the Build drops ``P1`` and fails creating it. The retry finds ``P1`` new,
    so nothing reaches ``Guard`` again; its date moved in the first Build, so
    a Build of Reporting still rebuilds the shortcut's reader."""

    from test_build_impact_lifecycle_cycle import REPORTING, pointer, warehouse_view

    life.edit(
        f"{REPORTING}/shortcuts.yml",
        pointer() + f"  {REPORTING}/Sales.Guarded: {SALES}/Tables/Sales.Guard\n",
    )
    life.edit(
        f"{REPORTING}/Sales.Reads.sql", warehouse_view("Sales.Reads", "Sales.Guarded")
    )
    installed = life.build(items=[REPORTING])
    assert installed.error is None and installed.result.succeeded, installed.error
    guard = NODES["Guard"].identity
    before = life.registered(guard)["build_datetime"]

    change(life, "P1")
    p1 = f"object-{identity('P1').replace('/', '--')}"
    first = life.build(items=[SALES], fail=lambda called: called == p1)
    assert failed(first)
    assert life.registered(identity("P1")) is None
    assert life.registered(guard)["build_datetime"] != before

    retry = life.build(items=[SALES])
    assert retry.error is None and retry.result.succeeded, retry.error
    assert identity("P1") in set(map(str, retry.selection.impact.new))
    assert guard not in set(map(str, retry.selection.impact.impacted))

    readers = life.build(items=[REPORTING])
    assert readers.error is None and readers.result.succeeded, readers.error
    assert f"{REPORTING}/Sales.Reads" in set(
        map(str, readers.selection.selected_for_drop)
    )


# --- confirmation -------------------------------------------------------------------


@weaver_test()
def test_declining_the_override_changes_nothing(life):
    before = snapshot(life)
    step = life.build(rebuild=[name("Guard")], answer=False)
    assert step.asked == [(identity("Guard"),)]
    refused_before_work(step, "Cancelled")
    assert snapshot(life) == before


@weaver_test()
def test_an_ordinary_rebuild_asks_nothing(life):
    before = snapshot(life)
    step = life.build(rebuild=[name("A")], answer=False)
    assert not step.asked
    assert_outcome(
        life,
        before,
        step,
        rebuilt=("A", *A_REACH),
        refreshed=A_POINTERS,
        kept=A_KEPT,
    )


@weaver_test()
def test_a_dry_run_never_asks(life):
    def refuse(_objects):
        raise AssertionError("a dry run asked")

    step = life.build(dry_run=True, rebuild=[name("Guard")], confirm=refuse)
    assert step.error is None, step.error
    assert not step.calls


@weaver_test()
@pytest.mark.parametrize(
    "arguments, answer, proceeds",
    [
        (["--non-interactive"], None, False),
        (["--non-interactive", "--yes"], None, True),
        ([], True, True),
        ([], False, False),
        (["--json"], None, False),
        (["--dry-run", "--non-interactive"], None, None),
    ],
    ids=["non-interactive", "yes", "accept", "decline", "json", "dry-run"],
)
def test_the_command_line_asks_or_requires_yes(life, arguments, answer, proceeds):
    before = snapshot(life)
    step = life.build(cli=["--rebuild", name("Guard"), *arguments], answer=answer)
    output = step.cli["stdout"] + step.cli["stderr"]
    if proceeds is None:
        assert step.cli["code"] == 0, output
        assert not step.calls
        assert "Prohibit rebuild; --rebuild" in output
        return
    if proceeds:
        assert step.cli["code"] == 0, output
        assert_outcome(life, before, step, rebuilt=("Guard", "P3"))
        return
    assert step.cli["code"] != 0
    assert not step.calls
    assert snapshot(life) == before
    if answer is None:
        assert "Confirmation required" in output and "Sales.Guard" in output
    else:
        assert "Cancelled" in output


# --- a borrowed mirror --------------------------------------------------------------


def borrow(life, short: str) -> None:
    """Record ``short`` as borrowed from a source estate, as Mirror leaves it."""

    from weaver.catalogue.tables import MIRROR
    from weaver.declaration.model import WeaverItemId

    node = NODES[short]
    item = WeaverItemId("Lakehouse", "Sales")
    schema, object_name = node.name.split(".")
    life.rows.setdefault(item, {}).setdefault(MIRROR.name, []).append(
        {
            "item_type": "Lakehouse",
            "item_name": "Sales",
            "schema_name": schema,
            "object_name": object_name,
            "source_workspace_name": "Source",
            "source_target_name": "Sales_Source",
            "source_schema_name": schema,
            "source_object_name": object_name,
            "physical_type": "table",
        }
    )
    held = life.physical.setdefault(node.target, {})
    held.setdefault("shortcut_tables", set()).add(node.name)
    life.contents.pop((node.target, node.area, node.name.casefold()), None)


@weaver_test()
def test_a_borrowed_protected_object_is_materialised_without_asking(life):
    borrow(life, "Kept")
    describe(life, "Kept")
    step = life.build(answer=False)
    assert not step.asked
    assert step.error is None, step.error
    assert step.result.succeeded, step.statuses
    assert f"materialise-{identity('Kept').replace('/', '--')}" in step.calls
    assert life.content(NODES["Kept"].target, "tables", name("Kept")) == "copied"
    assert life.content(NODES["KeptChild"].target, "tables", name("KeptChild")) == (
        "empty"
    )
    assert not life.table_rows("Mirror")


@weaver_test()
def test_a_reached_borrowed_protected_object_is_copied_in_and_re_dated(life):
    """R4: production keeps it, so it is copied in, Pending with its Bookmark,
    its readers rebuilt; R3a: its date moves."""

    borrow(life, "Guard")
    change(life, "P1")
    before = snapshot(life)
    step = life.build()
    assert step.error is None and step.result.succeeded, step.statuses
    guard = NODES["Guard"]
    assert f"materialise-{identity('Guard').replace('/', '--')}" in step.calls
    assert life.content(guard.target, "tables", guard.name) == "copied"
    assert life.status(guard.identity) == ("pending", before.status["Guard"][1])
    # Kept, so never withdrawn; its date moved before any work.
    certification = step.envelope["certification"]
    assert guard.identity not in certification["withdraw_before_work"]
    assert guard.identity in certification["date_before_work"]
    assert (
        life.registered(guard.identity)["build_datetime"]
        != (before.registry["Guard"]["build_datetime"])
    )
    assert life.content(NODES["P3"].target, "tables", name("P3")) == "empty"
    assert not life.table_rows("Mirror")
    assert_settled(life)


@weaver_test()
@pytest.mark.parametrize("cause", ["changed", "reached"])
def test_a_borrowed_object_production_reloads_is_built_fresh(life, cause):
    """R4: not Prohibit rebuild, so production drops and reloads it: no copy."""

    borrow(life, "B")
    change(life, "B" if cause == "changed" else "A")
    before = snapshot(life)
    step = life.build()
    assert step.error is None and step.result.succeeded, step.statuses
    b = NODES["B"]
    assert f"materialise-{identity('B').replace('/', '--')}" not in step.calls
    assert life.content(b.target, "tables", b.name) == "empty"
    result, bookmark = life.status(b.identity)
    assert result == "pending" and is_sentinel(bookmark)
    assert (
        life.registered(b.identity)["build_datetime"]
        != (before.registry["B"]["build_datetime"])
    )
    assert life.content(NODES["C"].target, "tables", name("C")) == "empty"
    assert not life.table_rows("Mirror")
    assert_settled(life)


@weaver_test()
@pytest.mark.parametrize("keep", [True, False], ids=["no_rebuild", "rebuilt"])
def test_a_borrowed_object_under_no_impact_keeps_its_date(life, keep):
    """Table 4: kept, it is copied in and set to load; rebuilt, it is built
    fresh. Either way its date is kept and its readers are not impacted."""

    borrow(life, "B")
    describe(life, "B")
    before = snapshot(life)
    directives = {"no_rebuild": [name("B")]} if keep else {}
    step = life.build(no_impact=[name("B")], **directives)
    assert step.error is None and step.result.succeeded, step.statuses
    b = NODES["B"]
    slug = b.identity.replace("/", "--")
    result, bookmark = life.status(b.identity)
    if keep:
        # Its declared shape is checked against its source before anything else.
        assert step.calls[0] == f"verify-{slug}"
        assert f"materialise-{slug}" in step.calls
        assert life.content(b.target, "tables", b.name) == "copied"
        assert (result, bookmark) == ("pending", before.status["B"][1])
        certification = step.envelope["certification"]
        assert b.identity not in certification["withdraw_before_work"]
        assert "date_before_work" not in certification
    else:
        assert f"materialise-{slug}" not in step.calls
        assert life.content(b.target, "tables", b.name) == "empty"
        assert result == "pending" and is_sentinel(bookmark)
    row = life.registered(b.identity)
    assert row["build_datetime"] == before.registry["B"]["build_datetime"]
    assert row["signature"] != before.registry["B"]["signature"]
    assert life.content(NODES["C"].target, "tables", name("C")) == "loaded"
    assert not life.table_rows("Mirror")
    assert_settled(life)


@weaver_test()
def test_a_borrowed_protected_object_named_in_rebuild_asks_and_is_reset(life):
    """Rule 2: reset as an empty local object, no longer borrowed."""

    borrow(life, "Kept")
    step = life.build(rebuild=[name("Kept")], answer=True)
    assert step.asked == [(identity("Kept"),)]
    assert step.error is None and step.result.succeeded, step.statuses
    assert f"materialise-{identity('Kept').replace('/', '--')}" not in step.calls
    assert life.content(NODES["Kept"].target, "tables", name("Kept")) == "empty"
    assert life.content(NODES["KeptChild"].target, "tables", name("KeptChild")) == (
        "empty"
    )
    assert not life.table_rows("Mirror")
    assert_settled(life)


@weaver_test()
def test_an_unchanged_borrowed_object_stays_borrowed(life):
    borrow(life, "Kept")
    step = life.build(no_impact=[name("Kept")], answer=False)
    assert step.error is None, step.error
    assert not object_actions(step, "Kept")
    assert life.table_rows("Mirror")


# --- the build selection --------------------------------------------------------------


def selection_text(*, rebuild=(), no_rebuild=(), no_impact=()) -> str:
    lines = []
    for key, values in (
        ("rebuild", rebuild),
        ("no_rebuild", no_rebuild),
        ("no_impact", no_impact),
    ):
        if values:
            lines.append(f"{key}:")
            lines.extend(f"  - '{value}'" for value in values)
    return "\n".join(lines) + "\n"


@weaver_test()
def test_a_build_selection_acts_as_its_flags_would(life, tmp_path):
    path = write_selection(
        tmp_path, selection_text(rebuild=[r"Sales\.Solo"], no_impact=[r"Sales\.Recent"])
    )
    change(life, "A", "Recent")

    preview = life.build(dry_run=True, build_selection=path)
    assert_previewed(
        preview,
        reasons={
            "Solo": "rebuild in build selection",
            "A": "changed",
            "Recent": "readers not impacted, by no_impact in build selection",
        },
    )
    flags = life.build(
        dry_run=True, rebuild=[r"Sales\.Solo"], no_impact=[r"Sales\.Recent"]
    )
    assert {str(each) for each in preview.selection.selected_for_build} == {
        str(each) for each in flags.selection.selected_for_build
    }

    before = snapshot(life)
    step = life.build(build_selection=path)
    rebuilt = ("Solo", "A", *A_REACH)
    assert_outcome(
        life,
        before,
        step,
        # A View stores nothing: rebuilt under no_impact, its date kept.
        rebuilt=(*rebuilt, "Recent"),
        refreshed=A_POINTERS,
        kept=A_KEPT,
        dated={*rebuilt, *A_POINTERS, *A_KEPT},
    )
    assert_settled(life)


@weaver_test()
def test_the_same_build_selection_given_twice_rebuilds_twice(life, tmp_path):
    path = write_selection(tmp_path, selection_text(rebuild=[r"Sales\.Solo"]))
    for _ in range(2):
        before = snapshot(life)
        step = life.build(build_selection=path)
        assert_outcome(life, before, step, rebuilt=("Solo",))
        life.load()


@weaver_test()
def test_build_selection_entries_and_flags_combine(life, tmp_path):
    path = write_selection(tmp_path, selection_text(rebuild=[r"Sales\.Solo"]))
    before = snapshot(life)
    step = life.build(build_selection=path, rebuild=[name("Root")])
    assert_outcome(
        life, before, step, rebuilt=("Solo", "Root", "Left", "Right", "Join")
    )


@weaver_test()
def test_a_build_selection_overriding_prohibit_rebuild_asks_like_the_flag(
    life, tmp_path
):
    path = write_selection(tmp_path, selection_text(rebuild=[r"Sales\.Kept"]))
    before = snapshot(life)
    declined = life.build(build_selection=path, answer=False)
    assert declined.asked == [(identity("Kept"),)]
    refused_before_work(declined, "Cancelled")
    assert snapshot(life) == before
    accepted = life.build(build_selection=path, answer=True)
    assert accepted.asked == [(identity("Kept"),)]
    assert_outcome(life, before, accepted, rebuilt=("Kept", "KeptChild"))


@weaver_test()
@pytest.mark.parametrize(
    "text, fragment",
    [
        ("{}\n", "names nothing"),
        ("rebuild: []\n", "names nothing"),
        ("rebuild: ['Sales\\.A']\nimpact: []\n", "unknown keys: impact"),
        ("rebuild: 'Sales\\.A'\n", "must be a list"),
        ("rebuild: ['(']\n", "not a valid regular expression"),
        ("rebuild: [Sales\n", "not valid YAML"),
        ("- Sales.A\n", "must be a mapping"),
        ("rebuild: ['Sales\\.Nothing']\n", "no object"),
    ],
    ids=[
        "empty",
        "empty-list",
        "unknown-key",
        "not-a-list",
        "bad-pattern",
        "bad-yaml",
        "not-a-mapping",
        "no-match",
    ],
)
def test_an_invalid_build_selection_is_refused_before_any_work(
    life, tmp_path, text, fragment
):
    path = write_selection(tmp_path, text)
    before = snapshot(life)
    step = life.build(build_selection=path)
    refused_before_work(step, fragment)
    assert snapshot(life) == before


@weaver_test()
def test_a_missing_build_selection_file_is_refused(life, tmp_path):
    step = life.build(build_selection=str(tmp_path / "absent.yml"))
    refused_before_work(step, "does not exist")


@weaver_test()
def test_a_build_selection_given_as_a_mapping_matches_the_file(life, tmp_path):
    mapping = {"rebuild": [r"Sales\.Solo"], "no_impact": [r"Sales\.B"]}
    path = write_selection(
        tmp_path, selection_text(rebuild=[r"Sales\.Solo"], no_impact=[r"Sales\.B"])
    )
    from_mapping = life.build(dry_run=True, build_selection=mapping)
    from_file = life.build(dry_run=True, build_selection=path)
    assert from_mapping.result.preview.to_mapping() == (
        from_file.result.preview.to_mapping()
    )


@weaver_test()
def test_a_bundle_freezes_its_build_selection_and_install_applies_it(life, tmp_path):
    path = write_selection(tmp_path, selection_text(rebuild=[r"Sales\.Kept"]))
    bundle = tmp_path / "bundle"
    written = life.build(
        build_selection=path, bundle_only=True, bundle_path=str(bundle), answer=True
    )
    assert written.error is None, written.error
    assert written.asked == [(identity("Kept"),)]
    assert not written.calls

    # The decisions are in the plan: the file can go before the install.
    (tmp_path / "selection.yml").unlink()
    before = snapshot(life)
    installed = life.install(bundle)
    assert installed.error is None, installed.error
    assert_outcome(life, before, installed, rebuilt=("Kept", "KeptChild"))


@weaver_test()
def test_a_declined_bundle_is_not_written(life, tmp_path):
    bundle = tmp_path / "bundle"
    step = life.build(
        rebuild=[name("Kept")], bundle_only=True, bundle_path=str(bundle), answer=False
    )
    refused_before_work(step, "Cancelled")
    assert not bundle.exists()


# --- parity ---------------------------------------------------------------------------


PARITY = {
    "rebuild-protected": (["--rebuild", "Sales.Guard"], {"rebuild": ["Sales.Guard"]}),
    "no_impact": (["--no-impact", "Sales.B"], {"no_impact": ["Sales.B"]}),
    "no_rebuild": (
        ["--no-rebuild", "Sales.B", "--no-impact", "Sales.B"],
        {"no_rebuild": ["Sales.B"], "no_impact": ["Sales.B"]},
    ),
    "both": (
        ["--rebuild", "Sales.A", "--no-impact", "Sales.WSum"],
        {"rebuild": ["Sales.A"], "no_impact": ["Sales.WSum"]},
    ),
}


@weaver_test()
@pytest.mark.parametrize("case", list(PARITY))
def test_the_command_line_and_python_build_alike(life, case, settled):
    import copy

    flags, options = PARITY[case]
    change(life, "A")
    python = life.build(**options, answer=True)
    python_state = copy.deepcopy((life.rows, life.contents))

    life.rows, life.physical, life.contents = copy.deepcopy(settled)
    command = life.build(cli=[*flags, "--yes"])
    assert command.cli["code"] == 0, command.cli
    assert sorted(command.calls) == sorted(python.calls)
    assert command.envelope == python.envelope
    assert life.contents == python_state[1]

    def certified(rows):
        return {
            str(item): sorted(
                (row["schema_name"], row["object_name"]) for row in tables["Registry"]
            )
            for item, tables in rows.items()
            if "Registry" in tables
        }

    assert certified(life.rows) == certified(python_state[0])


@weaver_test()
def test_the_dry_run_text_and_json_say_the_same(life, tmp_path):
    path = write_selection(tmp_path, selection_text(no_impact=[r"Sales\.Left"]))
    change(life, "Root")
    arguments = ["--dry-run", "--rebuild", "Sales.Guard", "--build-selection", path]
    text = life.build(cli=arguments).cli
    data = life.build(cli=[*arguments, "--json"]).cli
    assert text["code"] == 0 and data["code"] == 0, (text, data)
    preview = json.loads(data["stdout"])
    effects = preview["preview"]["effects"]
    for effect in effects:
        if effect.get("reason"):
            assert effect["reason"] in text["stdout"], effect
    reasons = {effect["name"]: effect.get("reason") for effect in effects}
    assert reasons["Sales.Guard"] == "--rebuild"
    assert reasons["Sales.Root"] == "changed"
    # Reached, so the build selection's no_impact sets nothing aside.
    assert reasons["Sales.Left"] == "impact from Sales.Root"
    assert "impact from Sales.Root" in reasons["Sales.Join"]
    directives = preview["preview"]["directives"]
    assert any(
        entry.get("from_selection_file") is True and entry.get("kind") == "no_impact"
        for entry in directives
    ), directives


@weaver_test()
def test_a_load_after_a_rebuild_finds_reset_run_state(life):
    life.build(rebuild=[name("A")])
    result, bookmark = life.status(identity("A"))
    assert result == "pending" and is_sentinel(bookmark)
    result, bookmark = life.status(identity("Solo"))
    assert result != "pending" and not is_sentinel(bookmark)
