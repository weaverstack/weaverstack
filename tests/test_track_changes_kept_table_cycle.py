"""``Track changes`` switched on an installed Table: what Build does, row for row.

AGENTS.md, Build selection, gives the rule as a table. Each row below is one
row of it, on each engine and for each way of keeping a Table's data:

    Situation                                    What Build does
    ───────────────────────────────────────────  ─────────────────────────────
    Kept Table, switched on                      altered with its data kept and
                                                 set to load; nothing physical.
                                                 Its Primary key row becomes its
                                                 tracked key, which its first
                                                 tracked load gives a Warehouse
                                                 table
      with no Cluster by header                  a Cluster by row on its delete
                                                 datetime, applied at its next
                                                 load
      with a stated or an empty Cluster by       that row
    Kept Table, switched off                     refused before any work
    Kept tracked Table, another change           altered as ever; its rows stay
    Table that is not kept, switched either way  rebuilt as its document declares
    A borrowed mirror kept and switched on       copied in; its rows as above
    Nothing switched                             nothing planned

Every case drives the public ``weaver.build`` over one settled estate
(:mod:`support.build_lifecycle`) and reads what the plan held and what the
estate holds afterwards. The expectations are written out by hand from the
table; nothing here asks the planner what it would do.
"""

from __future__ import annotations

import copy

import pytest
from support.build_lifecycle import Lifecycle, is_sentinel
from support.weaver_test import weaver_test
from test_cluster_by_property_cycle import (
    ENGINES,
    LAKE,
    OTHER,
    TARGETS,
    WAREHOUSE,
    Table,
    clustering,
    created_clustered,
    held,
    no_cluster_action,
    of,
    work,
)

#: On each engine: a Table of each declaration, rebuilt freely or protected.
PLAIN = {LAKE: Table(LAKE, "Order"), WAREHOUSE: Table(WAREHOUSE, "Ledger")}
TRACKED = {LAKE: Table(LAKE, "History"), WAREHOUSE: Table(WAREHOUSE, "Journal")}
GUARDED = {
    LAKE: Table(LAKE, "Guard", protected=True),
    WAREHOUSE: Table(WAREHOUSE, "Vault", protected=True),
}
GUARDED_TRACKED = {
    LAKE: Table(LAKE, "Archive", protected=True),
    WAREHOUSE: Table(WAREHOUSE, "Annals", protected=True),
}
INSTALLED_TRACKED = {*TRACKED.values(), *GUARDED_TRACKED.values()}
TABLES = (*PLAIN.values(), *GUARDED.values(), *INSTALLED_TRACKED)
DELETE_DATETIME = {LAKE: "row_delete_datetime", WAREHOUSE: "Row delete datetime"}
#: A Table's ``Primary key`` row: the declared key, and a tracked Table's.
KEY = {LAKE: "Id", WAREHOUSE: "Id"}
TRACKED_KEY = {LAKE: "Id, row_update_datetime", WAREHOUSE: "Id, Row update datetime"}

#: Each direction: the Table it starts from, and what its document then says.
SWITCHES = {
    "on": (PLAIN, GUARDED, True),
    "off": (TRACKED, GUARDED_TRACKED, False),
}

#: Each way of keeping a Table's data: the Table that starts untracked, the
#: one that starts tracked, and how the Build is asked.
KEEPS = {
    "Prohibit rebuild": (GUARDED, GUARDED_TRACKED, lambda table: {}),
    "no_rebuild": (PLAIN, TRACKED, lambda table: {"no_rebuild": [table.qualified]}),
}
KEPT_BY = {
    "Prohibit rebuild": "kept by Prohibit rebuild",
    "no_rebuild": "named in --no-rebuild",
}


def project() -> dict[str, str]:
    files = {
        f"{item}/schemas/Sales.yml": "Schema ID: Sales\nDescription: Sales.\n"
        for item in TARGETS
    }
    for table in TABLES:
        files[table.path] = table.write(tracked=table in INSTALLED_TRACKED)
    return files


@pytest.fixture(scope="module")
def settled(tmp_path_factory):
    """The estate built, loaded and settled: an unchanged Build plans nothing."""

    monkeypatch = pytest.MonkeyPatch()
    try:
        life = Lifecycle(
            tmp_path_factory.mktemp("settled") / "repo",
            project(),
            monkeypatch,
            targets=TARGETS,
        )
        first = life.build()
        assert first.error is None and first.result.succeeded, first.statuses
        life.load()
        assert life.build().result.succeeded
        assert not work(life.build())
        return copy.deepcopy((life.rows, life.physical, life.contents))
    finally:
        monkeypatch.undo()


@pytest.fixture
def life(settled, tmp_path, monkeypatch) -> Lifecycle:
    estate = Lifecycle(tmp_path / "repo", project(), monkeypatch, targets=TARGETS)
    estate.rows, estate.physical, estate.contents = copy.deepcopy(settled)
    return estate


def recorded(life, table) -> bool | None:
    """What ``_.TableDictionary`` records of whether the Table tracks changes."""

    return next(
        row.get("track_changes")
        for row in life.table_rows("TableDictionary")
        if (row["item_type"], row["item_name"]) == tuple(table.item.split("/"))
        and row["object_name"] == table.name
    )


def everything(life):
    return copy.deepcopy((life.rows, life.physical, life.contents))


def key(life, table) -> str | None:
    """The column set of the Table's ``Primary key`` row in ``_.KeyDictionary``."""

    from weaver.catalogue.tables import KEY_DICTIONARY, KEY_PRIMARY

    schema = "Tables/Sales" if table.engine == LAKE else "Sales"
    (found,) = [
        row["column_set"]
        for row in life.table_rows(KEY_DICTIONARY.name)
        if row["key_type"] == KEY_PRIMARY
        and (row["item_type"], row["item_name"]) == tuple(table.item.split("/"))
        and (row["schema_name"], row["object_name"]) == (schema, table.name)
    ]
    return found


def nothing_physical(step, table) -> None:
    """Build has no action that changes the Table's key or its clustering."""

    no_cluster_action(step)
    for action in work(step):
        assert action.kind != "key_table", action.id
        assert not action.id.startswith("key-"), action.id
    assert not {"build_table", "drop_table"} & set(of(step, table))


def actions(step) -> dict:
    return {action.id: action for _, _, action in step.plan.actions()}


def procedure(table) -> str:
    """The action that installs a Warehouse Table's load procedure."""

    return f"runtime-Warehouse--Reporting--procedure-_--Load-{table.qualified}"


# --- the estate as it starts --------------------------------------------------------


@weaver_test()
def test_the_catalogue_records_which_tables_track_changes(life):
    for table in TABLES:
        tracked = table in INSTALLED_TRACKED
        assert recorded(life, table) == (True if tracked else None)
        assert key(life, table) == (TRACKED_KEY if tracked else KEY)[table.engine]
        assert clustering(life, table) == (
            DELETE_DATETIME[table.engine] if tracked else None
        )


# --- a kept Table, switched on --------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("kept", KEEPS)
def test_a_kept_table_switched_on_is_altered_with_its_data_kept(life, engine, kept):
    untracked, _tracked, asked = KEEPS[kept]
    table = untracked[engine]
    was = held(life, table)
    life.edit(table.path, table.write(tracked=True))

    step = life.build(**asked(table))

    assert step.error is None and step.result.succeeded, step.statuses
    # Kept: never dropped or created. Its rows and its Bookmark stay, it is
    # set to load, and its Registry row moves to its document.
    assert table.identity in {str(identity) for identity in step.selection.kept}
    nothing_physical(step, table)
    assert life.content(table.target, "tables", table.qualified) == "loaded"
    assert was["status"] == ("succeeded", was["status"][1])
    assert life.status(table.identity) == ("pending", was["status"][1])
    assert not is_sentinel(was["status"][1])
    assert life.registered(table.identity)["signature"] != was["registry"]["signature"]
    # The record moves with the document's publication.
    assert recorded(life, table) is True
    # So do its key rows: the tracked key, and with no Cluster by header its
    # default clustering. Its next load makes the table match them.
    assert key(life, table) == TRACKED_KEY[engine]
    assert clustering(life, table) == DELETE_DATETIME[engine]
    # A Warehouse table's load procedure is the tracked one.
    if engine == WAREHOUSE:
        assert procedure(table) in step.calls
    # Settled: the next Build plans nothing.
    assert not work(life.build())


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("stated", ["", OTHER])
def test_a_stated_or_an_empty_cluster_by_is_kept_when_the_table_is_switched_on(
    life, engine, stated
):
    table = GUARDED[engine]
    life.edit(table.path, table.write(tracked=True, cluster_by=stated))

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    assert recorded(life, table) is True
    nothing_physical(step, table)
    assert key(life, table) == TRACKED_KEY[engine]
    assert clustering(life, table) == stated
    assert not work(life.build())


@weaver_test()
def test_a_bundle_carries_the_switch_to_install(life, tmp_path):
    table = PLAIN[WAREHOUSE]
    life.edit(table.path, table.write(tracked=True))
    bundle = tmp_path / "bundle"
    written = life.build(
        bundle_only=True, bundle_path=str(bundle), no_rebuild=[table.qualified]
    )
    assert written.error is None and not written.calls, written.error
    assert recorded(life, table) is None

    step = life.install(bundle)

    assert step.error is None, step.error
    assert not [call for call in step.calls if call.startswith("key-")]
    assert recorded(life, table) is True
    assert key(life, table) == TRACKED_KEY[WAREHOUSE]
    assert life.content(table.target, "tables", table.qualified) == "loaded"


# --- a borrowed mirror, kept and switched on -------------------------------------------


def borrow(life, table) -> None:
    """Record a Warehouse ``table`` as borrowed, as Mirror leaves it: a View."""

    from weaver.catalogue.tables import MIRROR
    from weaver.declaration.model import WeaverItemId

    item = WeaverItemId("Warehouse", "Reporting")
    life.rows.setdefault(item, {}).setdefault(MIRROR.name, []).append(
        {
            "item_type": "Warehouse",
            "item_name": "Reporting",
            "schema_name": "Sales",
            "object_name": table.name,
            "source_workspace_name": "Source",
            "source_target_name": "Reporting_Source",
            "source_schema_name": "Sales",
            "source_object_name": table.name,
            "physical_type": "view",
        }
    )
    held_in = life.physical.setdefault(table.target, {})
    held_in.get("tables", set()).discard(table.qualified)
    held_in.setdefault("views", set()).add(table.qualified)
    life.contents.pop((table.target, "tables", table.qualified.casefold()), None)


@weaver_test()
def test_a_borrowed_mirror_switched_on_is_copied_in_and_its_rows_published(life):
    """The copy is keyed and clustered as the catalogue said when the Build
    was planned. Its first tracked load gives it its tracked key."""

    table = GUARDED[WAREHOUSE]
    borrow(life, table)
    assert life.build().error is None
    life.edit(table.path, table.write(tracked=True))

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    copy_in = f"materialise-{table.slug}"
    assert table.identity in {str(i) for i in step.selection.materialised}
    no_cluster_action(step)
    assert not [call for call in step.calls if call.startswith("key-")]
    # The procedure is installed after the copy.
    assert copy_in in actions(step)[procedure(table)].depends_on
    assert step.calls.index(copy_in) < step.calls.index(procedure(table))
    assert life.content(table.target, "tables", table.qualified) == "copied"
    assert recorded(life, table) is True
    assert key(life, table) == TRACKED_KEY[WAREHOUSE]
    assert clustering(life, table) == DELETE_DATETIME[WAREHOUSE]
    assert not work(life.build())


# --- a kept Table, switched off --------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("kept", KEEPS)
def test_a_kept_table_switched_off_is_refused_before_any_work(life, engine, kept):
    _untracked, tracked, asked = KEEPS[kept]
    table = tracked[engine]
    was = everything(life)
    life.edit(table.path, table.write(tracked=False))

    step = life.build(**asked(table))

    assert str(step.error) == (
        "These objects cannot keep their data, because the new document changes "
        "their kind or physical shape and their data would be kept under a "
        f"definition it does not match:\n  {table.identity}, {KEPT_BY[kept]}: "
        "Track changes true becomes false, and its data holds ended rows, which "
        "an untracked load would compare with\nTo change its kind or shape, name "
        "it in rebuild, and not in no_rebuild, to reset its data; or keep its "
        "declared kind and shape."
    )
    # Before any work: nothing in the estate or the catalogue moved.
    assert everything(life) == was
    # A dry run refuses the same way.
    assert "Track changes" in str(life.build(dry_run=True, **asked(table)).error)


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("switch", SWITCHES)
def test_a_kept_table_named_in_rebuild_is_rebuilt_as_its_document_declares(
    life, engine, switch
):
    """The remedy the refusal gives, and for either switch a reset."""

    _plain, guarded, tracked = SWITCHES[switch]
    table = guarded[engine]
    life.edit(table.path, table.write(tracked=tracked))

    step = life.build(rebuild=[table.qualified], confirm=lambda *_: True)

    assert step.error is None and step.result.succeeded, step.statuses
    no_cluster_action(step)
    assert life.content(table.target, "tables", table.qualified) == "empty"
    assert recorded(life, table) == (True if tracked else None)
    assert not work(life.build())


# --- nothing switched -------------------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("kept", KEEPS)
def test_a_kept_tracked_table_is_altered_for_any_other_change(life, engine, kept):
    """The header as it was recorded refuses nothing and changes no key row."""

    _untracked, tracked, asked = KEEPS[kept]
    table = tracked[engine]
    was = held(life, table)
    life.edit(table.path, table.write(tracked=True, edited=True))

    step = life.build(**asked(table))

    assert step.error is None and step.result.succeeded, step.statuses
    nothing_physical(step, table)
    assert life.content(table.target, "tables", table.qualified) == "loaded"
    assert was["content"] == "loaded"
    assert recorded(life, table) is True
    assert key(life, table) == TRACKED_KEY[engine]
    assert clustering(life, table) == DELETE_DATETIME[engine]


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_kept_untracked_table_altered_for_another_change_keeps_its_rows(life, engine):
    table = GUARDED[engine]
    life.edit(table.path, table.write(edited=True))

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    nothing_physical(step, table)
    assert recorded(life, table) is None
    assert key(life, table) == KEY[engine]
    assert clustering(life, table) is None


@weaver_test()
def test_nothing_is_planned_where_nothing_changed(life):
    step = life.build(no_rebuild=[table.qualified for table in PLAIN.values()])
    assert step.error is None, step.error
    assert not work(step) and not step.calls


# --- a Table that is rebuilt ----------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("switch", SWITCHES)
def test_a_table_that_is_not_kept_is_rebuilt_as_its_document_now_declares(
    life, engine, switch
):
    plain, _guarded, tracked = SWITCHES[switch]
    table = plain[engine]
    life.edit(table.path, table.write(tracked=tracked))

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    # Dropped and created: its rows went, ended rows among them, and it is
    # set to load from the start. It is created with its key and clustering.
    no_cluster_action(step)
    assert life.content(table.target, "tables", table.qualified) == "empty"
    assert is_sentinel(life.status(table.identity)[1])
    clustered = DELETE_DATETIME[engine] if tracked else None
    assert created_clustered(step, table) == clustered
    assert clustering(life, table) == clustered
    assert key(life, table) == (TRACKED_KEY if tracked else KEY)[engine]
    assert recorded(life, table) == (True if tracked else None)
    assert not work(life.build())


# --- what the dry run says ------------------------------------------------------------


@weaver_test()
def test_the_dry_run_says_which_tables_start_tracking_changes(life):
    from weaver.dry_run import KEPT, UPDATED

    lake, warehouse = GUARDED[LAKE], PLAIN[WAREHOUSE]
    life.edit(lake.path, lake.write(tracked=True, cluster_by=""))
    life.edit(warehouse.path, warehouse.write(tracked=True))
    was = everything(life)

    preview = life.build(dry_run=True, no_rebuild=[warehouse.qualified])

    assert preview.error is None and not preview.calls, preview.error
    assert everything(life) == was
    said = sorted(
        (effect.name, effect.consequence, effect.kind, effect.detail)
        for effect in preview.result.preview.effects
    )
    assert said == [
        ("Sales.Guard", KEPT, "table", "Prohibit rebuild"),
        ("Sales.Guard", UPDATED, "table", "starts tracking changes; content kept"),
        ("Sales.Ledger", KEPT, "table", "content kept, named in --no-rebuild"),
        (
            "Sales.Ledger",
            UPDATED,
            "table",
            "copied into a table clustered by Row delete datetime at its next load; "
            "content kept",
        ),
        (
            "Sales.Ledger",
            UPDATED,
            "table",
            "starts tracking changes, keyed by Id, Row update datetime at its next "
            "load; content kept",
        ),
    ]
    text = preview.result.summary()
    assert (
        "    1 table, starts tracking changes; content kept\n"
        "      Sales.Guard (changed)\n"
    ) in text
    assert (
        "    1 table, starts tracking changes, keyed by Id, Row update datetime at "
        "its next load; content kept\n      Sales.Ledger (changed)\n"
    ) in text

    # Neither Table's key or clustering is an action of the Build.
    planned = [a["id"] for a in preview.result.preview.to_mapping()["actions"]]
    assert not [name for name in planned if name.startswith(("key-", "cluster-"))]
