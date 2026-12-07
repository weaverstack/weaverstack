"""``Cluster by`` is a property: what Build does about it, row for row.

AGENTS.md, Build selection, gives the rule as a table. Each row below is one
row of it, on each engine:

    Situation                                    What Build does
    ───────────────────────────────────────────  ─────────────────────────────
    New Table, or one this Build rebuilds        created clustered
    Installed Table, only Cluster by differs     clustered in place; nothing
                                                 else about it moves
    Kept and altered for another change, and     altered as ever, and clustered
      Cluster by differs too                     in place in the same Build
    Installed Table named in rebuild             rebuilt, created clustered
    A borrowed mirror                            nothing
    Nothing about clustering differs             no action, nothing read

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


# --- the estate ------------------------------------------------------------------


def lake_table(
    name,
    *,
    cluster_by=None,
    protected=False,
    edited=False,
    widened=False,
    tracked=False,
):
    """``cluster_by`` of ``None`` writes no header, and of ``""`` an empty one."""

    header = "" if cluster_by is None else f"Cluster by: {cluster_by}\n"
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
    header = "" if cluster_by is None else f"Cluster by: {cluster_by}\n\n"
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


def held(life, table):
    """Everything the catalogue and the estate hold for one Table, but its
    recorded clustering."""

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


def cluster_actions(step) -> list[str]:
    return sorted(a.id for a in work(step) if a.kind == "cluster_table")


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


def in_place(step, table, columns):
    """The plan clusters ``table`` in place by ``columns``, and records it."""

    cluster, record = f"cluster-{table.slug}", f"record-clustering-{table.slug}"
    assert cluster in cluster_actions(step), cluster_actions(step)
    actions = {action.id: action for _, _, action in step.plan.actions()}
    # The record needs its own action's success, and nothing certifies on it.
    assert cluster in actions[record].depends_on
    payload = json.loads(step.payloads[cluster])
    if table.engine == LAKE:
        assert actions[cluster].executor == "spark_table"
        assert payload["cluster_by"] == columns
        assert set(payload) == {"object", "cluster_by"}
    else:
        assert actions[cluster].executor == "cluster_warehouse_table"
        assert payload["cluster_by"] == columns
        assert "sys.index_columns" in payload["differs"]
    (statement,) = json.loads(step.payloads[record])
    value = "N'" + ", ".join(columns) + "'" if columns else "NULL"
    assert (
        f"SET [Cluster by] = {value}, [Row update datetime] = SYSDATETIME()"
        in statement
    )
    assert statement.startswith("UPDATE [_].[TableDictionary]\n")
    assert statement.endswith(f"AND [Object name] = N'{table.name}';")


def untouched(life, before, table):
    """Not dropped, not decertified, not set to load: nothing about it moved."""

    assert held(life, table) == before
    assert before["content"] == "loaded" and before["status"][0] == "succeeded"


# --- the rule table -----------------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_new_table_is_created_clustered(life, engine):
    new = Table(engine, "Fresh")
    life.edit(new.path, new.write(cluster_by=CLUSTERED))
    step = life.build()
    assert step.error is None and step.result.succeeded, step.statuses
    assert created_clustered(step, new) == CLUSTERED
    assert not cluster_actions(step)
    assert life.clustering(new.identity) == CLUSTERED


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_table_this_build_rebuilds_is_created_clustered(life, engine):
    table = ORDER[engine]
    life.edit(table.path, table.write(cluster_by=CLUSTERED, widened=True))
    step = life.build()
    assert step.error is None and step.result.succeeded, step.statuses
    assert created_clustered(step, table) == CLUSTERED
    assert not cluster_actions(step)
    assert life.content(table.target, "tables", table.qualified) == "empty"
    assert is_sentinel(life.status(table.identity)[1])
    assert life.clustering(table.identity) == CLUSTERED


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
def test_a_table_whose_only_difference_is_cluster_by_is_clustered_in_place(
    life, engine, asked
):
    table = ORDER[engine]
    before = held(life, table)
    reader = copy.deepcopy(life.registered(READER[engine][1]))
    life.edit(table.path, table.write(cluster_by=CLUSTERED))

    step = life.build(**ASKED[asked](table))

    assert step.error is None and step.result.succeeded, step.statuses
    # The whole plan: one physical action and one catalogue write.
    assert [action.id for action in work(step)] == [
        f"cluster-{table.slug}",
        f"record-clustering-{table.slug}",
    ]
    in_place(step, table, ["OrderDate", "Region"])
    # Not a changed document: selection holds nothing, and impact reaches nothing.
    selection = step.selection
    assert not selection.selected_for_build and not selection.selected_for_drop
    assert not selection.impact.changed and not selection.impact.impacted
    untouched(life, before, table)
    assert life.registered(READER[engine][1]) == reader
    assert life.clustering(table.identity) == CLUSTERED
    # Settled: the next Build plans nothing.
    assert not work(life.build())


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_clustering_is_changed_and_removed_in_place_too(life, engine):
    table = ORDER[engine]
    life.edit(table.path, table.write(cluster_by=CLUSTERED))
    assert life.build().result.succeeded
    before = held(life, table)

    life.edit(table.path, table.write(cluster_by=OTHER))
    changed = life.build()
    in_place(changed, table, ["Region"])
    assert life.clustering(table.identity) == OTHER

    life.edit(table.path, table.write())
    removed = life.build()
    in_place(removed, table, [])
    assert life.clustering(table.identity) is None
    untouched(life, before, table)


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_an_emptied_header_removes_clustering_in_place_as_a_removed_one_does(
    life, engine
):
    table = ORDER[engine]
    life.edit(table.path, table.write(cluster_by=CLUSTERED))
    assert life.build().result.succeeded
    before = held(life, table)

    life.edit(table.path, table.write(cluster_by=""))
    emptied = life.build()

    assert [action.id for action in work(emptied)] == [
        f"cluster-{table.slug}",
        f"record-clustering-{table.slug}",
    ]
    in_place(emptied, table, [])
    assert life.clustering(table.identity) is None
    untouched(life, before, table)
    # Absent and empty say the same of an untracked Table: nothing more to do.
    life.edit(table.path, table.write())
    assert not work(life.build())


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
    assert not cluster_actions(step)
    assert life.clustering(new.identity) == DELETE_DATETIME[engine]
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
    assert life.clustering(new.identity) == clustered
    assert not work(life.build())


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_tracked_tables_default_is_deployed_in_place_when_its_header_goes(
    life, engine
):
    new = Table(engine, "Fresh")
    life.edit(new.path, new.write(tracked=True, cluster_by=""))
    assert life.build().result.succeeded
    assert life.clustering(new.identity) is None

    life.edit(new.path, new.write(tracked=True))
    step = life.build()

    in_place(step, new, [DELETE_DATETIME[engine]])
    assert not step.selection.selected_for_build
    assert life.clustering(new.identity) == DELETE_DATETIME[engine]


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_kept_table_altered_for_another_change_is_clustered_in_the_same_build(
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
    # And clustered in place, after publication has certified the rest.
    in_place(step, table, ["OrderDate", "Region"])
    actions = {action.id: action for _, _, action in step.plan.actions()}
    assert "publish-registry" in actions[f"cluster-{table.slug}"].settle_after
    assert step.calls.index("publish-registry") < step.calls.index(
        f"cluster-{table.slug}"
    )
    assert life.clustering(table.identity) == CLUSTERED
    assert not work(life.build())


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_table_named_in_rebuild_is_rebuilt_and_created_clustered(life, engine):
    table = ORDER[engine]
    life.edit(table.path, table.write(cluster_by=CLUSTERED))
    step = life.build(rebuild=[table.qualified])
    assert step.error is None and step.result.succeeded, step.statuses
    assert created_clustered(step, table) == CLUSTERED
    assert not cluster_actions(step)
    assert life.content(table.target, "tables", table.qualified) == "empty"
    assert life.clustering(table.identity) == CLUSTERED


def borrow(life, table) -> None:
    """Record ``table`` as borrowed from a source estate, as Mirror leaves it."""

    from weaver.catalogue.tables import MIRROR
    from weaver.declaration.model import WeaverItemId

    item = WeaverItemId("Lakehouse", "Sales")
    life.rows.setdefault(item, {}).setdefault(MIRROR.name, []).append(
        {
            "item_type": "Lakehouse",
            "item_name": "Sales",
            "schema_name": "Sales",
            "object_name": table.name,
            "source_workspace_name": "Source",
            "source_target_name": "Sales_Source",
            "source_schema_name": "Sales",
            "source_object_name": table.name,
            "physical_type": "table",
        }
    )
    life.physical.setdefault(table.target, {}).setdefault("shortcut_tables", set()).add(
        table.qualified
    )
    life.contents.pop((table.target, "tables", table.qualified.casefold()), None)


@weaver_test()
def test_a_borrowed_mirror_is_left_alone(life):
    """It holds no data: nothing is planned, and its record stays the source's."""

    table = ORDER[LAKE]
    borrow(life, table)
    # A Build of a borrowing item publishes its lineage, header or no header.
    baseline = life.build()
    assert baseline.error is None, baseline.error
    before = held(life, table)
    life.edit(table.path, table.write(cluster_by=CLUSTERED))
    step = life.build()
    assert step.error is None, step.error
    assert not cluster_actions(step)
    assert step.calls == baseline.calls
    assert step.payloads == baseline.payloads
    assert held(life, table) == before
    assert life.clustering(table.identity) is None
    assert life.table_rows("Mirror")


@weaver_test()
def test_a_mirror_copied_in_is_clustered_by_its_copy_and_recorded(life):
    """An edited Prohibit rebuild mirror is copied in: the copy clusters it."""

    table = GUARD[LAKE]
    borrow(life, table)
    assert life.build().error is None
    life.edit(table.path, table.write(edited=True, cluster_by=CLUSTERED))
    step = life.build()
    assert step.error is None and step.result.succeeded, step.statuses
    copy_in = f"materialise-{table.slug}"
    assert json.loads(step.payloads[copy_in])["cluster_by"] == CLUSTERED.split(", ")
    assert not cluster_actions(step)
    assert life.content(table.target, "tables", table.qualified) == "copied"
    assert life.clustering(table.identity) == CLUSTERED
    assert not cluster_actions(life.build())


@weaver_test()
def test_nothing_is_planned_where_no_clustering_differs(life):
    for table in ORDER.values():
        life.edit(table.path, table.write(cluster_by=CLUSTERED))
    assert life.build().result.succeeded
    step = life.build()
    assert step.error is None, step.error
    assert not work(step) and not step.calls


# --- the record moves only on success -------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_failed_action_leaves_the_record_and_withholds_nothing_else(life, engine):
    table = ORDER[engine]
    other = ORDER[WAREHOUSE if engine == LAKE else LAKE]
    life.edit(table.path, table.write(cluster_by=CLUSTERED))
    life.edit(other.path, other.write(widened=True))

    step = life.build(fail=lambda action: action == f"cluster-{table.slug}")

    assert step.statuses[f"cluster-{table.slug}"] == "failed"
    # The record's write never ran, so the catalogue still says unclustered.
    assert f"record-clustering-{table.slug}" not in step.calls
    assert life.clustering(table.identity) is None
    # The other object was rebuilt and certified all the same.
    assert step.statuses["publish-registry"] == "succeeded"
    assert life.content(other.target, "tables", other.qualified) == "empty"
    assert life.registered(other.identity) is not None

    # The next ordinary Build plans the same action again, and nothing else.
    again = life.build()
    assert [action.id for action in work(again)] == [
        f"cluster-{table.slug}",
        f"record-clustering-{table.slug}",
    ]
    assert life.clustering(table.identity) == CLUSTERED


@weaver_test()
def test_one_tables_failure_does_not_keep_another_from_being_recorded(life):
    first, second = ORDER[LAKE], GUARD[LAKE]
    for table in (first, second):
        life.edit(table.path, table.write(cluster_by=CLUSTERED))
    step = life.build(fail=lambda action: action == f"record-clustering-{first.slug}")
    assert step.statuses[f"record-clustering-{second.slug}"] == "succeeded"
    assert life.clustering(first.identity) is None
    assert life.clustering(second.identity) == CLUSTERED


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_a_bundle_freezes_the_decision_and_install_carries_it_out(
    life, engine, tmp_path
):
    table = ORDER[engine]
    before = held(life, table)
    life.edit(table.path, table.write(cluster_by=CLUSTERED))
    bundle = tmp_path / "bundle"
    written = life.build(bundle_only=True, bundle_path=str(bundle))
    assert written.error is None and not written.calls, written.error
    assert life.clustering(table.identity) is None

    # The document moves on; the bundle still holds what it decided.
    life.edit(table.path, table.write(cluster_by=OTHER))
    step = life.install(bundle)
    assert step.error is None, step.error
    assert step.calls == [f"cluster-{table.slug}", f"record-clustering-{table.slug}"]
    assert json.loads(step.payloads[f"cluster-{table.slug}"])["cluster_by"] == [
        "OrderDate",
        "Region",
    ]
    assert life.clustering(table.identity) == CLUSTERED
    untouched(life, before, table)


# --- what the dry run says ------------------------------------------------------------


@weaver_test()
def test_the_dry_run_says_what_each_table_is_clustered_by_and_that_data_is_kept(life):
    from weaver.dry_run import UPDATED

    lake, warehouse, vault = ORDER[LAKE], ORDER[WAREHOUSE], GUARD[WAREHOUSE]
    life.edit(lake.path, lake.write(cluster_by=CLUSTERED))
    life.edit(warehouse.path, warehouse.write(cluster_by=OTHER))
    # Clustered first, so the dry run below removes it.
    life.edit(vault.path, vault.write(cluster_by=OTHER))
    assert life.build(items=[REPORTING]).result.succeeded
    life.edit(warehouse.path, warehouse.write(cluster_by=CLUSTERED))
    life.edit(vault.path, vault.write())

    preview = life.build(dry_run=True)

    assert preview.error is None and not preview.calls, preview.error
    said = {
        effect.name: (effect.consequence, effect.kind, effect.detail)
        for effect in preview.result.preview.effects
    }
    assert said == {
        "Sales.Order": (
            UPDATED,
            "table",
            "clustered by OrderDate, Region; content kept",
        ),
        "Sales.Ledger": (
            UPDATED,
            "table",
            "copied into a table clustered by OrderDate, Region; content kept",
        ),
        "Sales.Vault": (
            UPDATED,
            "table",
            "copied into a table that is not clustered; content kept",
        ),
    }
    text = preview.result.summary()
    assert "clustered by OrderDate, Region; content kept" in text
    assert "Sales.Order" in text and "Sales.Vault" in text

    mapping = preview.result.preview.to_mapping()
    assert mapping["clustering"]["in_place"] == {
        lake.identity: ["OrderDate", "Region"],
        warehouse.identity: ["OrderDate", "Region"],
        vault.identity: [],
    }
    by_id = {action["id"]: action for action in mapping["actions"]}
    assert by_id[f"cluster-{lake.slug}"]["consequences"] == [
        "Cluster the table as its document declares, keeping its rows"
    ]
    assert by_id[f"cluster-{warehouse.slug}"]["consequences"] == [
        "Copy the table into one clustered as its document declares and swap it "
        "into place, keeping its rows",
        "Wait for OneLake to hold the swapped table",
    ]
    assert not by_id[f"cluster-{lake.slug}"]["destructive"]
    assert by_id[f"cluster-{lake.slug}"]["table_shape"] is None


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

    assert not work(clustered) and not clustered.calls
    assert not cluster_actions(clustered)
    assert "clustering" not in clustered.envelope
    assert _plan(clustered) == _plan(plain)


@weaver_test()
def test_a_warehouse_only_clustering_change_needs_no_spark(life):
    table = ORDER[WAREHOUSE]
    life.edit(table.path, table.write(cluster_by=CLUSTERED))
    step = life.build()
    assert step.result.succeeded, step.statuses
    assert {action.executor for action in work(step)} == {
        "cluster_warehouse_table",
        "tsql_batch",
    }
    assert step.plan.execution.spark_home_target_id is None
    resources = {r for a in work(step) for r in a.resources}
    assert resources == {"warehouse:Reporting_WH", "warehouse:Weaver"}


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
def test_one_tables_change_adds_one_physical_action_and_one_catalogue_write(
    life, engine
):
    table = ORDER[engine]
    life.edit(table.path, table.write(cluster_by=CLUSTERED))
    step = life.build()
    actions = work(step)
    catalogue = step.plan.execution.catalogue_target_id
    targets = {
        action.id: batch.target_id
        for _, batch, action in step.plan.actions()
        if action.executor != "completion_gate"
    }
    physical = [a.id for a in actions if targets[a.id] != catalogue]
    writes = [a.id for a in actions if targets[a.id] == catalogue]
    assert physical == [f"cluster-{table.slug}"]
    assert writes == [f"record-clustering-{table.slug}"]
    assert len(json.loads(step.payloads[writes[0]])) == 1
