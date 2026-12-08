"""``Cluster by`` at Build: what Build does about it, row for row.

A Build creates a new Table clustered and publishes each Table's clustering
as its ``Cluster by`` row in ``_.KeyDictionary``. It never clusters an
installed Table: the Table's next load compares the row with the Table and
changes it. Each row below is one row of that rule, on each engine:

    Situation                                    What Build does
    ───────────────────────────────────────────  ─────────────────────────────
    New Table, or one this Build rebuilds        created clustered; its row
                                                 published
    Installed Table, only Cluster by differs     its row published and nothing
                                                 else; the dry run says what
                                                 its next load will do
    Header changed to an empty ``Cluster by:``   the row's column set becomes
                                                 empty text
    Header deleted                               the row is removed, and the
                                                 dry run says nothing
    Kept and altered for another change, and     altered as ever; its row
      Cluster by differs too                     published
    Installed Table named in rebuild             rebuilt, created clustered
    A borrowed mirror                            no physical action, nothing
                                                 said
    A mirror copied in                           a Warehouse copy is created
                                                 clustered as the catalogue's
                                                 row says, not the document;
                                                 the dry run says what its
                                                 next load will do
    Nothing about clustering differs             no action, nothing said

Every row drives the public ``weaver.build`` over one settled estate, through
the real planner and executor (:mod:`support.build_lifecycle`), and reads what
the plan held and what the estate holds afterwards. The expectations are
written out by hand from the table; nothing here asks the planner what it
would do.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from support.build_lifecycle import Lifecycle, is_sentinel
from support.weaver_test import weaver_test

SALES = "Lakehouse/Sales"
REPORTING = "Warehouse/Reporting"
TARGETS = {SALES: "Sales_LH", REPORTING: "Reporting_WH"}
LAKE, WAREHOUSE = "lakehouse", "warehouse"
ENGINES = (LAKE, WAREHOUSE)

CLUSTERED = "OrderDate, Region"
OTHER = "Region"

#: What a dry run says a Table's next load will do, on each engine.
NEXT_LOAD = {
    LAKE: {
        CLUSTERED: "clustered by OrderDate, Region at its next load; content kept",
        OTHER: "clustered by Region at its next load; content kept",
        "": "clustering removed at its next load; content kept",
    },
    WAREHOUSE: {
        CLUSTERED: (
            "copied into a table clustered by OrderDate, Region at its next load; "
            "content kept"
        ),
        OTHER: "copied into a table clustered by Region at its next load; content kept",
        "": (
            "copied into a table that is not clustered at its next load; content kept"
        ),
    },
}


# --- the estate ------------------------------------------------------------------


def _header(cluster_by) -> str:
    """``None`` writes no header, and an empty text an empty one."""

    if cluster_by is None:
        return ""
    return f"Cluster by: {cluster_by}".rstrip() + "\n"


def lake_table(
    name,
    *,
    cluster_by=None,
    protected=False,
    edited=False,
    widened=False,
    tracked=False,
):
    header = _header(cluster_by)
    header += "Track changes: true\n" if tracked else ""
    guard = "Prohibit rebuild: true\n" if protected else ""
    extra = "  Amount: double\n" if widened else ""
    return f'''"""
Table ID: Sales.{name}
Description: {"Edited." if edited else "A table."}
Lineage: A source system.
Primary key: Id
Dependencies: []
{guard}{header}Schema:
  Id: string
  OrderDate: date
  Region: string
{extra}"""
from weaver import Table

class Sales__{name}(Table):
    def read(self):
        return [], []
'''


def warehouse_table(
    name,
    *,
    cluster_by=None,
    protected=False,
    edited=False,
    widened=False,
    tracked=False,
):
    header = _header(cluster_by) and _header(cluster_by) + "\n"
    header += "Track changes: true\n\n" if tracked else ""
    guard = "Prohibit rebuild: true\n\n" if protected else ""
    extra = ", cast(null as int) as Amount" if widened else ""
    return f"""/*
Table ID: Sales.{name}

Description: {"Edited." if edited else "A table."}

Lineage: Inline.

Primary key: Id

Dependencies: []

{guard}{header}*/
select cast(1 as int) as Id, cast(null as date) as OrderDate,
       cast(null as varchar(20)) as Region{extra}
"""


def view(name, dep):
    return f"""/*
View ID: Sales.{name}

Description: A view.

Lineage: ${dep}

Dependencies:
  - {dep}
*/
select Id from {dep}
"""


@dataclass(frozen=True)
class Table:
    """One Table of the estate: where it lives and how its file is written."""

    engine: str
    name: str
    protected: bool = False

    @property
    def item(self) -> str:
        return SALES if self.engine == LAKE else REPORTING

    @property
    def target(self) -> str:
        return TARGETS[self.item]

    @property
    def qualified(self) -> str:
        return f"Sales.{self.name}"

    @property
    def identity(self) -> str:
        area = "Tables/" if self.engine == LAKE else ""
        return f"{self.item}/{area}{self.qualified}"

    @property
    def slug(self) -> str:
        return self.identity.replace("/", "--")

    @property
    def path(self) -> str:
        if self.engine == LAKE:
            return f"{SALES}/Tables/Sales__{self.name}.py"
        return f"{REPORTING}/Sales.{self.name}.sql"

    def write(self, **options) -> str:
        write = lake_table if self.engine == LAKE else warehouse_table
        return write(self.name, protected=self.protected, **options)


ORDER = {LAKE: Table(LAKE, "Order"), WAREHOUSE: Table(WAREHOUSE, "Ledger")}
GUARD = {
    LAKE: Table(LAKE, "Guard", protected=True),
    WAREHOUSE: Table(WAREHOUSE, "Vault", protected=True),
}
READER = {
    LAKE: (f"{SALES}/Tables/Sales.Recent.sql", f"{SALES}/Tables/Sales.Recent"),
    WAREHOUSE: (f"{REPORTING}/Sales.Summary.sql", f"{REPORTING}/Sales.Summary"),
}
TABLES = (*ORDER.values(), *GUARD.values())


def project() -> dict[str, str]:
    files = {
        f"{SALES}/schemas/Sales.yml": "Schema ID: Sales\nDescription: Sales.\n",
        f"{REPORTING}/schemas/Sales.yml": "Schema ID: Sales\nDescription: Sales.\n",
        READER[LAKE][0]: view("Recent", "Sales.Order"),
        READER[WAREHOUSE][0]: view("Summary", "Sales.Ledger"),
    }
    for table in TABLES:
        files[table.path] = table.write()
    return files


@pytest.fixture(scope="module")
def settled(tmp_path_factory):
    """The estate after one Build of everything and one load: nothing clustered."""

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
        # The Build after the first establishes the run state the catalogue
        # could not hold before it existed; from then an unchanged Build is empty.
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


# --- what each row reads ------------------------------------------------------------


def clustering(life, table) -> str | None:
    """The column set of the Table's ``Cluster by`` row, or ``None`` with no row."""

    from weaver.catalogue.tables import KEY_CLUSTER, KEY_DICTIONARY

    item_type, item_name = table.item.split("/")
    schema = "Tables/Sales" if table.engine == LAKE else "Sales"
    found = [
        row["column_set"]
        for row in life.table_rows(KEY_DICTIONARY.name)
        if row["key_type"] == KEY_CLUSTER
        and (row["item_type"], row["item_name"]) == (item_type, item_name)
        and (row["schema_name"], row["object_name"]) == (schema, table.name)
    ]
    assert len(found) <= 1, found
    return found[0] if found else None


def held(life, table):
    """Everything the catalogue and the estate hold for one Table, but its
    clustering row."""

    return {
        "registry": copy.deepcopy(life.registered(table.identity)),
        "status": life.status(table.identity),
        "content": life.content(table.target, "tables", table.qualified),
    }


def work(step) -> list:
    """The plan's actions that do something: every action but its gates."""

    return [
        action
        for _, _, action in step.plan.actions()
        if action.executor != "completion_gate"
    ]


def of(step, table) -> list[str]:
    """The kinds of the actions the plan holds for one Table."""

    return sorted(
        action.kind
        for action in work(step)
        if action.resource_node_id == table.identity
    )


def no_cluster_action(step) -> None:
    """Build has no action that clusters a Table, and no record of its own."""

    for action in work(step):
        assert action.kind != "cluster_table", action.id
        assert action.executor != "cluster_warehouse_table", action.id
        assert not action.id.startswith(("cluster-", "record-clustering-")), action.id
    assert "clustering" not in step.envelope
    # No stage of its own either: the plan names no property phase.
    assert '"property"' not in json.dumps(step.plan.to_mapping(), default=str)


def created_clustered(step, table) -> str | None:
    """What the Table's create action clusters it by, read from its payload."""

    (create,) = [
        action
        for action in work(step)
        if action.resource_node_id == table.identity and action.kind == "build_table"
    ]
    payload = step.payloads[create.id].decode()
    if table.engine == LAKE:
        return ", ".join(json.loads(payload)["cluster_by"]) or None
    marker = "cluster by ("
    if marker not in payload:
        return None
    columns = payload.split(marker, 1)[1].split(")", 1)[0]
    return columns.replace("[", "").replace("]", "")


def _cluster_rows(statement, table) -> list[str]:
    """The ``Cluster by`` column sets one statement's row values hold for a Table."""

    schema = "Tables/Sales" if table.engine == LAKE else "Sales"
    item_type, item_name = table.item.split("/")
    row = (
        f"(N'{item_type}', N'{item_name}', N'{schema}', N'{table.name}', "
        "N'Cluster by', N'"
    )
    return [part.split("'", 1)[0] for part in statement.split(row)[1:]]


def published(step, table) -> list[str]:
    """The ``Cluster by`` column sets the Build's publication merges for a Table."""

    return [
        columns
        for statement in json.loads(step.payloads["publish-catalogue"])
        if statement.startswith("MERGE INTO [_].[KeyDictionary]")
        for columns in _cluster_rows(statement, table)
    ]


def kept(step, table) -> list[str]:
    """The ``Cluster by`` column sets the publication's delete keeps for a Table.

    A publication that removes a row deletes every ``_.KeyDictionary`` row of
    the item that it does not list. A row is keyed by its column set, so a
    changed set is the old row removed and a new one merged.
    """

    item_type, item_name = table.item.split("/")
    scope = f"WHERE [Item type] = N'{item_type}' AND [Item name] = N'{item_name}'"
    (delete,) = [
        statement
        for statement in json.loads(step.payloads["publish-catalogue"])
        if statement.startswith("DELETE FROM [_].[KeyDictionary]")
        and scope in statement
    ]
    return _cluster_rows(delete, table)


def untouched(life, before, table):
    """Not dropped, not decertified, not set to load: nothing about it moved."""

    assert held(life, table) == before
    assert before["content"] == "loaded" and before["status"][0] == "succeeded"


def said(preview) -> dict:
    return {
        effect.name: (effect.consequence, effect.kind, effect.detail)
        for effect in preview.result.preview.effects
    }


# --- the rule table -----------------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_new_table_is_created_clustered(life, engine):
    new = Table(engine, "Fresh")
    life.edit(new.path, new.write(cluster_by=CLUSTERED))
    step = life.build()
    assert step.error is None and step.result.succeeded, step.statuses
    assert created_clustered(step, new) == CLUSTERED
    no_cluster_action(step)
    assert published(step, new) == [CLUSTERED]
    assert clustering(life, new) == CLUSTERED


#: A tracked Table's delete datetime, as each engine spells it.
DELETE_DATETIME = {LAKE: "row_delete_datetime", WAREHOUSE: "Row delete datetime"}


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_tracked_table_is_created_clustered_by_its_delete_datetime(life, engine):
    new = Table(engine, "Fresh")
    life.edit(new.path, new.write(tracked=True))
    step = life.build()
    assert step.error is None and step.result.succeeded, step.statuses
    assert created_clustered(step, new) == DELETE_DATETIME[engine]
    no_cluster_action(step)
    assert published(step, new) == [DELETE_DATETIME[engine]]
    assert clustering(life, new) == DELETE_DATETIME[engine]
    assert not work(life.build())


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("stated, clustered", [("", None), (OTHER, OTHER)])
def test_a_stated_header_replaces_a_tracked_tables_default(
    life, engine, stated, clustered
):
    new = Table(engine, "Fresh")
    life.edit(new.path, new.write(tracked=True, cluster_by=stated))
    step = life.build()
    assert step.error is None and step.result.succeeded, step.statuses
    assert created_clustered(step, new) == clustered
    assert published(step, new) == [stated]
    assert clustering(life, new) == stated
    assert not work(life.build())


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_tracked_tables_default_is_published_when_its_header_goes(life, engine):
    """The Table is not touched: its next load clusters it by the default."""

    new = Table(engine, "Fresh")
    life.edit(new.path, new.write(tracked=True, cluster_by=""))
    assert life.build().result.succeeded
    assert clustering(life, new) == ""

    life.edit(new.path, new.write(tracked=True))
    preview = life.build(dry_run=True)
    step = life.build()

    assert [action.id for action in work(step)] == ["publish-catalogue"]
    assert not step.selection.selected_for_build
    assert published(step, new) == [DELETE_DATETIME[engine]]
    assert clustering(life, new) == DELETE_DATETIME[engine]
    wording = (
        "copied into a table clustered by" if engine == WAREHOUSE else "clustered by"
    )
    assert f"{wording} {DELETE_DATETIME[engine]} at its next load; content kept" in str(
        preview.result
    )


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_table_this_build_rebuilds_is_created_clustered(life, engine):
    table = ORDER[engine]
    life.edit(table.path, table.write(cluster_by=CLUSTERED, widened=True))
    step = life.build()
    assert step.error is None and step.result.succeeded, step.statuses
    assert created_clustered(step, table) == CLUSTERED
    no_cluster_action(step)
    assert life.content(table.target, "tables", table.qualified) == "empty"
    assert is_sentinel(life.status(table.identity)[1])
    assert clustering(life, table) == CLUSTERED


#: The same Build, however it is asked: no directive is needed, and none
#: changes it.
ASKED = {
    "plain": lambda table: {},
    "no_rebuild": lambda table: {"no_rebuild": [table.qualified]},
    "no_impact": lambda table: {"no_impact": [table.qualified]},
}


@weaver_test()
@pytest.mark.parametrize("asked", ASKED)
@pytest.mark.parametrize("engine", ENGINES)
def test_a_table_whose_only_difference_is_cluster_by_has_its_row_published(
    life, engine, asked
):
    from weaver.dry_run import UPDATED

    table = ORDER[engine]
    before = held(life, table)
    reader = copy.deepcopy(life.registered(READER[engine][1]))
    life.edit(table.path, table.write(cluster_by=CLUSTERED))

    preview = life.build(dry_run=True, **ASKED[asked](table))
    assert preview.error is None and not preview.calls, preview.error
    assert said(preview) == {
        table.qualified: (UPDATED, "table", NEXT_LOAD[engine][CLUSTERED])
    }

    step = life.build(**ASKED[asked](table))

    assert step.error is None and step.result.succeeded, step.statuses
    # The whole plan: one catalogue write, and nothing done to the table.
    assert [action.id for action in work(step)] == ["publish-catalogue"]
    assert of(step, table) == []
    no_cluster_action(step)
    assert published(step, table) == [CLUSTERED]
    # Not a changed document: selection holds nothing, and impact reaches nothing.
    selection = step.selection
    assert not selection.selected_for_build and not selection.selected_for_drop
    assert not selection.impact.changed and not selection.impact.impacted
    untouched(life, before, table)
    assert life.registered(READER[engine][1]) == reader
    assert clustering(life, table) == CLUSTERED
    # Settled: the next Build plans nothing and says nothing.
    again = life.build(dry_run=True)
    assert not work(again) and not said(again)


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_changed_header_and_an_empty_one_move_the_row_and_nothing_else(life, engine):
    from weaver.dry_run import UPDATED

    table = ORDER[engine]
    life.edit(table.path, table.write(cluster_by=CLUSTERED))
    assert life.build().result.succeeded
    before = held(life, table)

    life.edit(table.path, table.write(cluster_by=OTHER))
    assert said(life.build(dry_run=True)) == {
        table.qualified: (UPDATED, "table", NEXT_LOAD[engine][OTHER])
    }
    changed = life.build()
    assert [action.id for action in work(changed)] == ["publish-catalogue"]
    assert published(changed, table) == kept(changed, table) == [OTHER]
    assert clustering(life, table) == OTHER

    # An empty header is a statement: the Table is to be unclustered.
    life.edit(table.path, table.write(cluster_by=""))
    assert said(life.build(dry_run=True)) == {
        table.qualified: (UPDATED, "table", NEXT_LOAD[engine][""])
    }
    emptied = life.build()
    assert [action.id for action in work(emptied)] == ["publish-catalogue"]
    # Empty text, never NULL: the column is not nullable.
    assert published(emptied, table) == kept(emptied, table) == [""]
    assert clustering(life, table) == ""
    no_cluster_action(emptied)
    untouched(life, before, table)
    assert not work(life.build())


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_an_empty_header_on_a_table_with_no_row_says_nothing(life, engine):
    """A Table with no row is taken as not clustered, so nothing will change."""

    table = ORDER[engine]
    life.edit(table.path, table.write(cluster_by=""))
    assert not said(life.build(dry_run=True))
    step = life.build()
    assert [action.id for action in work(step)] == ["publish-catalogue"]
    assert published(step, table) == [""]
    assert clustering(life, table) == ""


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_deleted_header_removes_the_row_and_nothing_else(life, engine):
    """Silence says nothing about the installed table: it keeps its clustering."""

    table = ORDER[engine]
    life.edit(table.path, table.write(cluster_by=CLUSTERED))
    assert life.build().result.succeeded
    before = held(life, table)

    life.edit(table.path, table.write())
    assert not said(life.build(dry_run=True))
    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    assert [action.id for action in work(step)] == ["publish-catalogue"]
    # Nothing merged for it, and the delete no longer keeps its row.
    assert published(step, table) == [] and kept(step, table) == []
    no_cluster_action(step)
    assert clustering(life, table) is None
    untouched(life, before, table)
    assert not work(life.build())


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_kept_table_altered_for_another_change_has_its_row_published_too(
    life, engine
):
    table = GUARD[engine]
    before = held(life, table)
    life.edit(table.path, table.write(cluster_by=CLUSTERED, edited=True))

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    # Altered as ever: kept, its data and Bookmark with it, and set to load.
    assert table.identity in {str(i) for i in step.selection.kept}
    assert life.content(table.target, "tables", table.qualified) == "loaded"
    assert life.status(table.identity) == ("pending", before["status"][1])
    assert "build_table" not in of(step, table)
    no_cluster_action(step)
    assert published(step, table) == [CLUSTERED]
    assert clustering(life, table) == CLUSTERED
    assert not work(life.build())


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_table_named_in_rebuild_is_rebuilt_and_created_clustered(life, engine):
    table = ORDER[engine]
    life.edit(table.path, table.write(cluster_by=CLUSTERED))
    step = life.build(rebuild=[table.qualified])
    assert step.error is None and step.result.succeeded, step.statuses
    assert created_clustered(step, table) == CLUSTERED
    no_cluster_action(step)
    assert life.content(table.target, "tables", table.qualified) == "empty"
    assert clustering(life, table) == CLUSTERED


@weaver_test()
def test_nothing_is_planned_where_no_clustering_differs(life):
    for table in ORDER.values():
        life.edit(table.path, table.write(cluster_by=CLUSTERED))
    assert life.build().result.succeeded
    step = life.build()
    assert step.error is None, step.error
    assert not work(step) and not step.calls
    assert not said(life.build(dry_run=True))


# --- mirrors --------------------------------------------------------------------------


def borrow(life, table) -> None:
    """Record ``table`` as borrowed from a source estate, as Mirror leaves it.

    A Lakehouse Table is a shortcut onto its source, and a Warehouse Table a
    wrapper View over it.
    """

    from weaver.catalogue.tables import MIRROR
    from weaver.declaration.model import WeaverItemId

    item_type, item_name = table.item.split("/")
    lake = table.engine == LAKE
    life.rows.setdefault(WeaverItemId(item_type, item_name), {}).setdefault(
        MIRROR.name, []
    ).append(
        {
            "item_type": item_type,
            "item_name": item_name,
            "schema_name": "Sales",
            "object_name": table.name,
            "source_workspace_name": "Source",
            "source_target_name": "Sales_Source" if lake else "Reporting_Source",
            "source_schema_name": "Sales",
            "source_object_name": table.name,
            "physical_type": "table" if lake else "view",
        }
    )
    held = life.physical.setdefault(table.target, {})
    if lake:
        held.setdefault("shortcut_tables", set()).add(table.qualified)
    else:
        held.get("tables", set()).discard(table.qualified)
        held.setdefault("views", set()).add(table.qualified)
    life.contents.pop((table.target, "tables", table.qualified.casefold()), None)


def mirrored(life, table, *, source) -> None:
    """``table`` as Mirror leaves it, its source's ``Cluster by`` row with it.

    ``source`` is what the source's document declared when it was mirrored:
    the fork copies the row that document published.
    """

    life.edit(table.path, table.write(cluster_by=source))
    assert life.build().result.succeeded
    borrow(life, table)
    # A Build of a borrowing item publishes its lineage; the row stays.
    assert life.build().error is None
    assert clustering(life, table) == source


def copy_statements(step, table) -> list[str]:
    """What the real copy executor sends a Warehouse for the plan's own action."""

    from weaver.build_bundle.executors import (
        InstallationContext,
        ResolvedTarget,
        default_executors,
    )
    from weaver.build_bundle.targets import BoundTarget
    from weaver.targets import ItemRef

    (action,) = [a for a in work(step) if a.id == f"materialise-{table.slug}"]
    sent: list[str] = []

    class Resolver:
        workspace = SimpleNamespace(id="workspace-id", name="Source")

        def external_item(self, target, *, item_type, workspace):
            assert (item_type, workspace) == ("Warehouse", "Source")
            return SimpleNamespace(
                id="source-id", workspace_id="workspace-id", name=target
            )

    context = InstallationContext(
        resolver=Resolver(),
        store=None,
        target=ResolvedTarget(
            BoundTarget(
                "reporting",
                "warehouse",
                "destination-id",
                item_name=table.target,
                workspace_id="workspace-id",
            ),
            ItemRef(table.target),
            destination=None,
        ),
        sql=SimpleNamespace(execute_script=sent.append),
    )
    default_executors()["materialise_mirror"].execute(
        action, step.payloads[action.id], context
    )
    return sent


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_borrowed_mirror_is_left_alone(life, engine):
    """It holds no data: nothing is planned on it, and the dry run says nothing.

    Its document's row is published like any other Table's, so the catalogue
    then records what the document declares and no longer what the source has.
    """

    table = ORDER[engine]
    borrow(life, table)
    baseline = life.build()
    assert baseline.error is None, baseline.error
    before = held(life, table)
    life.edit(table.path, table.write(cluster_by=CLUSTERED))

    assert not said(life.build(dry_run=True))
    step = life.build()

    assert step.error is None, step.error
    assert step.calls == baseline.calls == ["publish-catalogue"]
    assert of(step, table) == []
    no_cluster_action(step)
    assert held(life, table) == before
    assert life.table_rows("Mirror")
    assert published(step, table) == [CLUSTERED]
    assert clustering(life, table) == CLUSTERED


@weaver_test()
@pytest.mark.parametrize("source", [OTHER, "", None])
def test_a_warehouse_mirror_copied_in_is_created_clustered_as_the_catalogue_says(
    life, source
):
    """An edited Prohibit rebuild mirror is copied in, clustered as its source is.

    The catalogue's row is the source's until this Build publishes; the
    document's own ``Cluster by`` reaches the copy at its next load.
    """

    table = GUARD[WAREHOUSE]
    mirrored(life, table, source=source)
    life.edit(table.path, table.write(edited=True, cluster_by=CLUSTERED))

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    copy_in = f"materialise-{table.slug}"
    assert copy_in in step.calls
    payload = json.loads(step.payloads[copy_in])
    clause = ""
    if source:
        assert payload["cluster_by"] == source.split(", ")
        clause = " with (cluster by ([Region]))"
    else:
        # Not clustered, or nothing recorded: the copy is a plain one.
        assert "cluster_by" not in payload
    assert copy_statements(step, table) == [
        "DROP VIEW [Sales].[Vault];",
        f"CREATE TABLE [Sales].[Vault]{clause} AS SELECT * FROM "
        "[Reporting_Source].[Sales].[Vault];",
        "EXEC [_].[Reconcile keys] @object_name = N'Sales.Vault', "
        "@item_name = N'Reporting';",
    ]
    no_cluster_action(step)
    assert life.content(table.target, "tables", table.qualified) == "copied"
    # The same Build publishes the document's row, for the copy's next load.
    assert published(step, table) == [CLUSTERED]
    assert clustering(life, table) == CLUSTERED
    assert not work(life.build())


@weaver_test()
def test_a_lakehouse_mirror_copied_in_carries_no_clustering(life):
    """A Lakehouse copy takes its source's clustering with its definition."""

    table = GUARD[LAKE]
    mirrored(life, table, source=OTHER)
    life.edit(table.path, table.write(edited=True, cluster_by=CLUSTERED))

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    payload = json.loads(step.payloads[f"materialise-{table.slug}"])
    assert "cluster_by" not in payload
    no_cluster_action(step)
    assert life.content(table.target, "tables", table.qualified) == "copied"
    assert published(step, table) == [CLUSTERED]
    assert clustering(life, table) == CLUSTERED


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("declared", [CLUSTERED, OTHER])
def test_the_dry_run_says_what_a_mirror_copied_in_does_at_its_next_load(
    life, engine, declared
):
    """A copy keeps its data, clustered as its source is, until its next load."""

    from weaver.dry_run import UPDATED

    table = GUARD[engine]
    mirrored(life, table, source=OTHER)
    life.edit(table.path, table.write(edited=True, cluster_by=declared))

    preview = life.build(dry_run=True)

    assert preview.error is None and not preview.calls, preview.error
    next_load = {
        effect.name: (effect.consequence, effect.kind, effect.detail)
        for effect in preview.result.preview.effects
        if "at its next load" in effect.detail
    }
    expected = (
        {table.qualified: (UPDATED, "table", NEXT_LOAD[engine][declared])}
        if declared != OTHER
        else {}
    )
    assert next_load == expected


# --- a bundle ---------------------------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_bundle_freezes_the_row_and_install_publishes_it(life, engine, tmp_path):
    table = ORDER[engine]
    before = held(life, table)
    life.edit(table.path, table.write(cluster_by=CLUSTERED))
    bundle = tmp_path / "bundle"
    written = life.build(bundle_only=True, bundle_path=str(bundle))
    assert written.error is None and not written.calls, written.error
    assert clustering(life, table) is None

    # The document moves on; the bundle still holds what it decided.
    life.edit(table.path, table.write(cluster_by=OTHER))
    step = life.install(bundle)

    assert step.error is None, step.error
    assert step.calls == ["publish-catalogue"]
    assert published(step, table) == [CLUSTERED]
    no_cluster_action(step)
    untouched(life, before, table)


# --- what the dry run says ------------------------------------------------------------


@weaver_test()
def test_the_dry_run_says_what_each_tables_next_load_will_do(life):
    from weaver.dry_run import UPDATED

    lake, warehouse, vault = ORDER[LAKE], ORDER[WAREHOUSE], GUARD[WAREHOUSE]
    life.edit(lake.path, lake.write(cluster_by=CLUSTERED))
    life.edit(warehouse.path, warehouse.write(cluster_by=OTHER))
    # Clustered first, so the dry run below removes it.
    life.edit(vault.path, vault.write(cluster_by=OTHER))
    assert life.build(items=[REPORTING]).result.succeeded
    life.edit(warehouse.path, warehouse.write(cluster_by=CLUSTERED))
    life.edit(vault.path, vault.write(cluster_by=""))

    preview = life.build(dry_run=True)

    assert preview.error is None and not preview.calls, preview.error
    assert said(preview) == {
        "Sales.Order": (UPDATED, "table", NEXT_LOAD[LAKE][CLUSTERED]),
        "Sales.Ledger": (UPDATED, "table", NEXT_LOAD[WAREHOUSE][CLUSTERED]),
        "Sales.Vault": (UPDATED, "table", NEXT_LOAD[WAREHOUSE][""]),
    }
    text = preview.result.summary()
    assert NEXT_LOAD[LAKE][CLUSTERED] in text
    assert "Sales.Order" in text and "Sales.Vault" in text

    # The plan holds the catalogue write and nothing that clusters a Table.
    mapping = preview.result.preview.to_mapping()
    assert "clustering" not in mapping
    assert [
        action["id"]
        for action in mapping["actions"]
        if action["executor"] != "completion_gate"
    ] == ["publish-catalogue"]


# --- the cost guard ---------------------------------------------------------------------


def _plan(step) -> dict:
    """The plan as it is frozen, less what names the project's own bytes."""

    mapping = json.loads(json.dumps(step.plan.to_mapping(), default=str))
    mapping.pop("bundle_id", None)
    mapping.get("build_envelope", {}).pop("repository_signature", None)
    return mapping


@weaver_test()
def test_an_unchanged_estate_plans_what_it_plans_with_no_cluster_by_anywhere(
    tmp_path, monkeypatch
):
    """A Build that changes no clustering costs what it cost without the header."""

    def estate(name, **options):
        files = project()
        for table in TABLES:
            files[table.path] = table.write(**options)
        return Lifecycle(tmp_path / name / "repo", files, monkeypatch, targets=TARGETS)

    def unchanged(estate):
        first = estate.build()
        assert first.error is None and first.result.succeeded, first.statuses
        estate.load()
        assert estate.build().result.succeeded
        return estate.build()

    # Both before either builds: a Lifecycle wraps the Session it finds.
    estates = estate("plain"), estate("clustered", cluster_by=CLUSTERED)
    plain, clustered = (unchanged(one) for one in estates)

    for step in (plain, clustered):
        assert not work(step) and not step.calls
        no_cluster_action(step)
        frozen = json.dumps(_plan(step))
        assert '"property"' not in frozen and "cluster" not in frozen.casefold()
    assert _plan(clustered) == _plan(plain)


@weaver_test()
def test_a_warehouse_only_change_plans_no_physical_action_and_no_spark(life):
    table = ORDER[WAREHOUSE]
    life.edit(table.path, table.write(cluster_by=CLUSTERED))
    step = life.build()
    assert step.result.succeeded, step.statuses
    catalogue = step.plan.execution.catalogue_target_id
    assert {
        (action.id, action.executor, batch.target_id)
        for _, batch, action in step.plan.actions()
        if action.executor != "completion_gate"
    } == {("publish-catalogue", "tsql_batch", catalogue)}
    assert step.plan.execution.spark_home_target_id is None
    assert {r for action in work(step) for r in action.resources} == {
        "warehouse:Weaver"
    }
