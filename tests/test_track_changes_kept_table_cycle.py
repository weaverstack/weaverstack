"""``Track changes`` switched on an installed Table: what Build does, row for row.

AGENTS.md, Build selection, gives the rule as a table. Each row below is one
row of it, on each engine and for each way of keeping a Table's data:

    Situation                                    What Build does
    ───────────────────────────────────────────  ─────────────────────────────
    Kept Table, switched on                      altered with its data kept and
                                                 set to load; a Warehouse table
                                                 takes its tracked key first, a
                                                 Lakehouse Table nothing physical
      with no Cluster by header                  clustered by its delete
                                                 datetime, in place
      with a stated or an empty Cluster by       that value
    Kept Table, switched off                     refused before any work
    Kept tracked Table, another change           altered as ever; no key change
    Table that is not kept, switched either way  rebuilt as its document declares
    A borrowed mirror kept and switched on       copied in, then keyed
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
    cluster_actions,
    created_clustered,
    held,
    in_place,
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


def key_actions(step) -> list[str]:
    return sorted(a.id for a in work(step) if a.kind == "key_table")


def actions(step) -> dict:
    return {action.id: action for _, _, action in step.plan.actions()}


def before(step, action_id) -> set[str]:
    """Every action that ``action_id`` runs after, by either kind of edge."""

    planned = actions(step)
    found, waiting = set(), [action_id]
    while waiting:
        action = planned[waiting.pop()]
        for earlier in (*action.depends_on, *action.settle_after):
            if earlier not in found:
                found.add(earlier)
                waiting.append(earlier)
    return found


def procedure(table) -> str:
    """The action that installs a Warehouse Table's load procedure."""

    return f"runtime-Warehouse--Reporting--procedure-_--Load-{table.qualified}"


def declared(text: str) -> str:
    """A Warehouse Table's file with its columns declared, so its shape is checked."""

    return text.replace(
        "Dependencies: []\n\n",
        "Dependencies: []\n\nSchema:\n  Id: int\n  OrderDate: date\n"
        "  Region: varchar(20)\n\n",
    )


# --- the estate as it starts --------------------------------------------------------


@weaver_test()
def test_the_catalogue_records_which_tables_track_changes(life):
    for table in TABLES:
        assert recorded(life, table) == (True if table in INSTALLED_TRACKED else None)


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
    assert not {"build_table", "drop_table"} & set(of(step, table))
    assert life.content(table.target, "tables", table.qualified) == "loaded"
    assert was["status"] == ("succeeded", was["status"][1])
    assert life.status(table.identity) == ("pending", was["status"][1])
    assert not is_sentinel(was["status"][1])
    assert life.registered(table.identity)["signature"] != was["registry"]["signature"]
    # The record moves with the document's publication.
    assert recorded(life, table) is True
    # A Warehouse table takes its tracked key; a Lakehouse Table has none.
    keyed = [f"key-{table.slug}"] if engine == WAREHOUSE else []
    assert key_actions(step) == keyed
    assert [call for call in step.calls if call.startswith("key-")] == keyed
    # With no Cluster by header its default changed too, and is deployed.
    in_place(step, table, [DELETE_DATETIME[engine]])
    assert life.clustering(table.identity) == DELETE_DATETIME[engine]
    # Settled: the next Build plans nothing.
    assert not work(life.build())


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("stated, clustered", [("", []), (OTHER, [OTHER])])
def test_a_stated_or_an_empty_cluster_by_is_kept_when_the_table_is_switched_on(
    life, engine, stated, clustered
):
    table = GUARDED[engine]
    life.edit(table.path, table.write(tracked=True, cluster_by=stated))

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    assert recorded(life, table) is True
    if clustered:
        in_place(step, table, clustered)
    else:
        assert not cluster_actions(step)
    assert life.clustering(table.identity) == (", ".join(clustered) or None)
    assert not work(life.build())


@weaver_test()
def test_a_warehouse_tables_key_change_compares_first_and_writes_in_one_transaction(
    life,
):
    table = GUARDED[WAREHOUSE]
    life.edit(table.path, table.write(tracked=True))

    step = life.build()

    assert step.payloads[f"key-{table.slug}"].decode() == (
        """/* weaver generated key change. */
set nocount on;

declare @weaver_constraint sysname;
declare @weaver_key nvarchar(max);
declare @weaver_drop nvarchar(max);

select @weaver_constraint = max(k.name),
    @weaver_key = string_agg(convert(nvarchar(max), quotename(c.name)), N', ')
        within group (order by ic.key_ordinal)
from sys.key_constraints as k
inner join sys.index_columns as ic
    on ic.[object_id] = k.parent_object_id
    and ic.index_id = k.unique_index_id
inner join sys.columns as c
    on c.[object_id] = ic.[object_id]
    and c.column_id = ic.column_id
where k.parent_object_id = object_id(N'[Sales].[Vault]')
    and k.[type] = 'PK';

if coalesce(@weaver_key, N'') <> N'[Id], [Row update datetime]'
begin
    begin try
        begin transaction;
        if @weaver_constraint is not null
        begin
            set @weaver_drop = N'alter table [Sales].[Vault] drop constraint '
                + quotename(@weaver_constraint) + N';';
            exec sys.sp_executesql @weaver_drop;
        end;
        alter table [Sales].[Vault] add constraint [PK_Vault] primary key \
nonclustered ([Id], [Row update datetime]) not enforced;
        commit transaction;
    end try
    begin catch
        if @@trancount > 0 rollback transaction;
        throw;
    end catch;
end;
"""
    )


@weaver_test()
def test_the_key_change_script_quotes_what_it_names():
    from weaver.build_bundle.in_place import warehouse_key_change
    from weaver.declaration.source import read_source_document

    text = (
        "/*\nTable ID: Sales.It's [here]\n\nDescription: A table.\n\n"
        "Lineage: Inline.\n\nPrimary key: Order ID, Line\n\nTrack changes: true\n\n"
        "Dependencies: []\n*/\nselect 1 as [Order ID], 2 as Line\n"
    )
    document = read_source_document(
        "Sales.It's [here].sql", text.encode(), "Warehouse"
    ).document

    script = warehouse_key_change(document)

    name = "[Sales].[It''s [here]]]"
    assert f"where k.parent_object_id = object_id(N'{name}')" in script
    assert f"set @weaver_drop = N'alter table {name} drop constraint '" in script
    assert (
        "<> N'[Order ID], [Line], [Row update datetime]'\n" in script
        and "primary key nonclustered ([Order ID], [Line], [Row update datetime])"
        in script
    )
    # Compared, then dropped only where there is a constraint, then added.
    order = [
        script.index(marker)
        for marker in (
            "from sys.key_constraints",
            "if coalesce(@weaver_key, N'') <>",
            "begin transaction;",
            "if @weaver_constraint is not null",
            "drop constraint",
            "add constraint",
            "commit transaction;",
            "if @@trancount > 0 rollback transaction;",
            "throw;",
        )
    ]
    assert order == sorted(order)


@weaver_test()
def test_the_key_change_follows_the_checks_and_precedes_the_load_procedure(life):
    table = GUARDED[WAREHOUSE]
    life.edit(table.path, declared(table.write(tracked=True)))

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    planned = actions(step)
    key = planned[f"key-{table.slug}"]
    assert (key.kind, key.executor) == ("key_table", "tsql")
    # After every preparation step and its own shape check.
    assert set(key.depends_on) == {
        f"verify-{table.slug}",
        "catalogue-before-build",
        "runtime-state-reconciliation",
    }
    # The load procedure is installed on a table that has its key.
    assert key.id in planned[procedure(table)].depends_on
    # Inside the physical gate: publication waits on the key change.
    assert key.id in before(step, "complete-physical-work")
    assert "complete-physical-work" in planned["publish-catalogue"].depends_on
    # It occupies its Warehouse's lane, as any T-SQL action does.
    assert key.resources == ("warehouse:Reporting_WH",)
    for earlier, later in (
        (f"verify-{table.slug}", key.id),
        (key.id, procedure(table)),
        (procedure(table), "publish-registry"),
    ):
        assert step.calls.index(earlier) < step.calls.index(later)


@weaver_test()
def test_the_key_change_precedes_the_swap_that_clusters_the_same_table(life):
    """The swap adds the key again, so the two never touch the table at once."""

    table = GUARDED[WAREHOUSE]
    life.edit(table.path, table.write(tracked=True))

    step = life.build()

    key, swap = f"key-{table.slug}", f"cluster-{table.slug}"
    assert actions(step)[swap].executor == "cluster_warehouse_table"
    # The swap settles after the last publication, which needs the key change.
    assert "publish-registry" in actions(step)[swap].settle_after
    assert key in before(step, "publish-registry")
    assert key in before(step, swap) and swap not in before(step, key)
    assert step.calls.index(key) < step.calls.index(swap)
    # A Warehouse-only switch needs no Spark.
    assert step.plan.execution.spark_home_target_id is None


@weaver_test()
def test_a_failed_key_change_certifies_nothing_and_is_planned_again(life):
    table = GUARDED[WAREHOUSE]
    was = held(life, table)
    life.edit(table.path, table.write(tracked=True))

    step = life.build(fail=lambda action: action == f"key-{table.slug}")

    assert not step.result.succeeded
    assert step.statuses[f"key-{table.slug}"] == "failed"
    # The procedure is not installed on a table without its key, and nothing
    # is published: the record and the Registry row stay as they were.
    assert procedure(table) not in step.calls
    assert not {"publish-catalogue", "publish-registry"} & set(step.calls)
    assert recorded(life, table) is None
    assert life.registered(table.identity)["signature"] == was["registry"]["signature"]
    assert life.content(table.target, "tables", table.qualified) == "loaded"

    # The next Build plans the key change again, and finishes the switch.
    again = life.build()
    assert again.error is None and again.result.succeeded, again.statuses
    assert key_actions(again) == [f"key-{table.slug}"]
    assert procedure(table) in again.calls
    assert recorded(life, table) is True
    assert not work(life.build())


@weaver_test()
def test_a_bundle_carries_the_key_change_to_install(life, tmp_path):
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
    assert f"key-{table.slug}" in step.calls
    assert recorded(life, table) is True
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
def test_a_borrowed_mirror_switched_on_is_copied_in_and_then_keyed(life):
    """The copy has no key constraint, so the key change adds one."""

    table = GUARDED[WAREHOUSE]
    borrow(life, table)
    assert life.build().error is None
    life.edit(table.path, table.write(tracked=True))

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    copy_in, key = f"materialise-{table.slug}", f"key-{table.slug}"
    assert table.identity in {str(i) for i in step.selection.materialised}
    assert key_actions(step) == [key]
    # The key is added to the copy, and the procedure is installed after it.
    assert copy_in in actions(step)[key].depends_on
    assert {copy_in, key} <= set(actions(step)[procedure(table)].depends_on)
    assert step.calls.index(copy_in) < step.calls.index(key)
    assert step.calls.index(key) < step.calls.index(procedure(table))
    assert life.content(table.target, "tables", table.qualified) == "copied"
    assert recorded(life, table) is True
    # The copy was created clustered, so nothing is clustered in place.
    assert not cluster_actions(step)
    assert life.clustering(table.identity) == DELETE_DATETIME[WAREHOUSE]
    assert not key_actions(life.build())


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
    assert not key_actions(step)
    assert life.content(table.target, "tables", table.qualified) == "empty"
    assert recorded(life, table) == (True if tracked else None)
    assert not work(life.build())


# --- nothing switched -------------------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("kept", KEEPS)
def test_a_kept_tracked_table_is_altered_for_any_other_change(life, engine, kept):
    """The header as it was recorded refuses nothing and changes no key."""

    _untracked, tracked, asked = KEEPS[kept]
    table = tracked[engine]
    was = held(life, table)
    life.edit(table.path, table.write(tracked=True, edited=True))

    step = life.build(**asked(table))

    assert step.error is None and step.result.succeeded, step.statuses
    assert not key_actions(step)
    assert life.content(table.target, "tables", table.qualified) == "loaded"
    assert was["content"] == "loaded"
    assert recorded(life, table) is True
    assert life.clustering(table.identity) == DELETE_DATETIME[engine]


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_kept_untracked_table_altered_for_another_change_gets_no_key_change(
    life, engine
):
    table = GUARDED[engine]
    life.edit(table.path, table.write(edited=True))

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    assert not key_actions(step) and not cluster_actions(step)
    assert recorded(life, table) is None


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
    # set to load from the start. It is created with its key, so none changes.
    assert not key_actions(step)
    assert life.content(table.target, "tables", table.qualified) == "empty"
    assert is_sentinel(life.status(table.identity)[1])
    clustered = DELETE_DATETIME[engine] if tracked else None
    assert created_clustered(step, table) == clustered
    assert life.clustering(table.identity) == clustered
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
            "copied into a table clustered by Row delete datetime; content kept",
        ),
        (
            "Sales.Ledger",
            UPDATED,
            "table",
            "starts tracking changes, keyed by Id, Row update datetime; content kept",
        ),
    ]
    text = preview.result.summary()
    assert (
        "    1 table, starts tracking changes; content kept\n"
        "      Sales.Guard (changed)\n"
    ) in text
    assert (
        "    1 table, starts tracking changes, keyed by Id, Row update datetime; "
        "content kept\n      Sales.Ledger (changed)\n"
    ) in text

    by_id = {a["id"]: a for a in preview.result.preview.to_mapping()["actions"]}
    key = by_id[f"key-{warehouse.slug}"]
    assert key["consequences"] == [
        "Give the table the key its document declares, keeping its rows"
    ]
    assert not key["destructive"] and key["classification"] == "update"
    assert f"key-{lake.slug}" not in by_id
