"""``Cluster by`` added to installed Tables: a Build records it, a load applies it.

:func:`run` is given a Session and drives the public operations over one
project: the Tables whose clustering path differs, a View on each engine
reading one of them, and a Lakehouse Table reading a Warehouse table through a
shortcut.

.. code-block:: text

    Lakehouse   Sales.PyOrder      Python, declared schema, primary key
                Sales.SqlOrder     Spark SQL, inferred schema
                Sales.OrderView    reads Sales.PyOrder
                Sales.TickingCopy  reads the Warehouse's Sales.Ticking
    Warehouse   Sales.Keyed        T-SQL, primary key and identity column
                Sales.Plain        T-SQL, inferred schema, no primary key
                Sales.Ticking      T-SQL, every row changes at every load
                Sales.KeyedView    reads Sales.Keyed

    1  Build and Load       nothing is clustered
    2  add Cluster by       the Build writes each Table's dictionary row, and
                            nothing else moves
    3  Load                 each Table is clustered before its load, and the
                            run reports it; TickingCopy reads the rows written
                            after its source was swapped
    4  Load again           nothing is repaired and no table is copied
    5  Build, unchanged     nothing is planned

A Warehouse clusters a table by swapping a copy into its place, which replaces
its OneLake folder. ``Sales.Ticking`` changes every row at every load, so
``Sales.TickingCopy`` holding the tick its source holds says the run waited
for the copy and for the load's own commit after it.

A desktop calls it with its ``ConsoleSession``; Fabric is sent this module's
source and calls it with a ``NotebookSession``. It imports only Weaver and the
standard library, so both positions run the same code and are held to the same
expectations (:func:`assert_journey`). Each state is read once, as one payload.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

SCHEMA = "Sales"
LAKE = "Lakehouse/Sales"
HOUSE = "Warehouse/Reporting"
ROWS = 300

#: What each Table is clustered by once its document says so.
CLUSTERED = {
    "PyOrder": ["OrderDate", "Region"],
    "SqlOrder": ["OrderDate"],
    "Keyed": ["OrderDate", "Region"],
    "Plain": ["OrderDate"],
    "Ticking": ["OrderId"],
}
LAKE_TABLES = ("PyOrder", "SqlOrder")
HOUSE_TABLES = ("Keyed", "Plain", "Ticking")
LAKE_VIEW = "OrderView"
HOUSE_VIEW = "KeyedView"


# --- the project ----------------------------------------------------------------------


def _header(name, clustered):
    return f"Cluster by: {', '.join(CLUSTERED[name])}\n\n" if clustered else ""


def _py_order(clustered):
    return f'''"""
Table ID: {SCHEMA}.PyOrder

Description: Orders, read by Python.

Lineage: Generated rows.

Dependencies: []

Primary key: OrderId

{_header("PyOrder", clustered)}Schema:
  OrderId: bigint
  OrderDate: date
  Region: string
"""

from weaver import Table


class {SCHEMA}__PyOrder(Table):
    def read(self):
        return self.spark.range({ROWS}).selectExpr(
            "id as OrderId",
            "date_add(DATE'2026-01-01', cast(id % 30 as int)) as OrderDate",
            "concat('R', cast(id % 7 as string)) as Region",
        )
'''


def _sql_order(clustered):
    return f"""/*
Table ID: {SCHEMA}.SqlOrder

Description: Orders, read by Spark SQL.

Lineage: Generated rows.

Dependencies: []

{_header("SqlOrder", clustered)}*/
select id as OrderId
     , date_add(DATE'2026-01-01', cast(id % 30 as int)) as OrderDate
     , concat('R', cast(id % 7 as string)) as Region
  from range({ROWS});
"""


def _order_view():
    return f"""/*
View ID: {SCHEMA}.{LAKE_VIEW}

Description: Orders by region.

Lineage: ${SCHEMA}.PyOrder

Dependencies:
  - {SCHEMA}.PyOrder
*/
select Region, count(*) as Orders from {SCHEMA}.PyOrder group by Region
"""


_HOUSE_SELECT = f"""select cast(value as int) as OrderId
     , dateadd(day, value % 30, cast('2026-01-01' as date)) as OrderDate
     , cast(concat('R', value % 7) as varchar(20)) as Region
  from generate_series(1, {ROWS})
"""


def _keyed(clustered):
    return f"""/*
Table ID: {SCHEMA}.Keyed

Description: Orders with a key and a surrogate.

Lineage: Generated rows.

Dependencies: []

Primary key: OrderId

Identity: OrderKey

{_header("Keyed", clustered)}Schema:
  OrderId: int
  OrderDate: date
  Region: varchar(20)
*/
{_HOUSE_SELECT}"""


def _plain_orders(clustered):
    return f"""/*
Table ID: {SCHEMA}.Plain

Description: Orders with no key.

Lineage: Generated rows.

Dependencies: []

{_header("Plain", clustered)}*/
{_HOUSE_SELECT}"""


def _ticking(clustered):
    return f"""/*
Table ID: {SCHEMA}.Ticking

Description: Orders whose every row changes at every load.

Lineage: Generated rows, stamped when they are read.

Dependencies: []

Primary key: OrderId

{_header("Ticking", clustered)}Schema:
  OrderId: int
  LoadTick: bigint
*/
select cast(value as int) as OrderId
     , datediff_big(millisecond, cast('2026-01-01' as datetime2(3)), sysutcdatetime()) as LoadTick
  from generate_series(1, {ROWS})
"""


_SHORTCUTS = f"""from weaver import Shortcut

WH__Ticking = Shortcut(
    shortcut_type="table",
    target_type="logical",
    target="{HOUSE}/{SCHEMA}.Ticking",
)
"""

_TICKING_COPY = f'''"""
Table ID: {SCHEMA}.TickingCopy

Description: The Warehouse's ticking orders, back in a Lakehouse.

Lineage: The Warehouse's {SCHEMA}.Ticking, through this item's shortcut.

Primary key: OrderId

Schema:
  OrderId: integer
  LoadTick: bigint
"""

from shortcuts import WH__Ticking

from weaver import Table


class {SCHEMA}__TickingCopy(Table):
    def read(self):
        return WH__Ticking(self).dataframe().select("OrderId", "LoadTick")
'''


def _keyed_view():
    return f"""/*
View ID: {SCHEMA}.{HOUSE_VIEW}

Description: Orders by region.

Lineage: ${SCHEMA}.Keyed

Dependencies:
  - {SCHEMA}.Keyed
*/
select Region, count(*) as Orders from {SCHEMA}.Keyed group by Region
"""


def write_project(root, *, clustered) -> None:
    """Write both items, with or without each Table's ``Cluster by``."""

    lake = Path(root) / "Lakehouse" / LAKE.split("/")[1]
    house = Path(root) / "Warehouse" / HOUSE.split("/")[1]
    files = {
        lake
        / "schemas"
        / f"{SCHEMA}.yml": f"Schema ID: {SCHEMA}\nDescription: Orders.\n",
        house
        / "schemas"
        / f"{SCHEMA}.yml": f"Schema ID: {SCHEMA}\nDescription: Orders.\n",
        lake / "Tables" / f"{SCHEMA}__PyOrder.py": _py_order(clustered),
        lake / "Tables" / f"{SCHEMA}.SqlOrder.sql": _sql_order(clustered),
        lake / "Tables" / f"{SCHEMA}.{LAKE_VIEW}.sql": _order_view(),
        lake / "schemas" / "WH.yml": "Schema ID: WH\nDescription: The Warehouse.\n",
        lake / "shortcuts.py": _SHORTCUTS,
        lake / "Tables" / f"{SCHEMA}__TickingCopy.py": _TICKING_COPY,
        house / f"{SCHEMA}.Keyed.sql": _keyed(clustered),
        house / f"{SCHEMA}.Plain.sql": _plain_orders(clustered),
        house / f"{SCHEMA}.Ticking.sql": _ticking(clustered),
        house / f"{SCHEMA}.{HOUSE_VIEW}.sql": _keyed_view(),
    }
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


# --- what each state is read as -------------------------------------------------------


def _plain(value):
    return json.loads(json.dumps(value, default=str))


def lake_evidence(spark, workspace_name, lakehouse):
    """Both Lakehouse Tables and the View, read where Spark is."""

    def named(name):
        return f"`{workspace_name}`.`{lakehouse}`.`{SCHEMA}`.`{name}`"

    def decoded(value):
        return json.loads(value) if isinstance(value, str) else value

    tables = {}
    for name in ("PyOrder", "SqlOrder"):
        detail = spark.sql(f"DESCRIBE DETAIL {named(name)}").collect()[0].asDict()
        history = spark.sql(f"DESCRIBE HISTORY {named(name)}").collect()
        rows = spark.sql(
            "SELECT count(*) AS n, "
            "sum(cast(xxhash64(to_json(struct(*))) AS decimal(38, 0))) AS h "
            f"FROM {named(name)}"
        ).collect()[0]
        tables[name] = {
            "clustering": list(decoded(detail.get("clusteringColumns")) or []),
            "rows": [int(rows["n"]), str(rows["h"])],
            "operations": [
                row["operation"] for row in sorted(history, key=lambda r: r["version"])
            ],
        }
    view = spark.sql(f"DESCRIBE TABLE EXTENDED {named('OrderView')}").collect()
    created = [row["data_type"] for row in view if row["col_name"] == "Created Time"]
    regions = spark.sql(f"SELECT count(*) AS n FROM {named('OrderView')}").collect()
    copied = spark.sql(
        f"SELECT count(*) AS n, max(LoadTick) AS tick FROM {named('TickingCopy')}"
    ).collect()[0]
    return {
        "tables": tables,
        "view": {"created": created, "rows": int(regions[0]["n"])},
        "ticking": [int(copied["n"]), copied["tick"]],
    }


def _house_evidence(session, warehouse):
    from weaver.targets import ItemRef, WarehouseTarget

    where = f"t.schema_id = schema_id(N'{SCHEMA}')"

    def rows(name, surrogate):
        keys = (
            "count(distinct [OrderKey]) as keys, "
            "sum(cast([OrderKey] as decimal(38, 0))) as key_sum, "
            if surrogate
            else ""
        )
        return (
            f"select count(*) as n, {keys}"
            "checksum_agg(checksum([OrderId], [OrderDate], [Region])) as chk, "
            "convert(varchar(30), min([Row insert datetime]), 126) as first_insert, "
            "convert(varchar(30), max([Row insert datetime]), 126) as last_insert "
            f"from [{SCHEMA}].[{name}]"
        )

    # A system view and a user table cannot share a Warehouse query.
    tables, clustering, constraints, identity, keyed, plain, ticking, view, regions = (
        session.query_tsql_sets(
            [
                f"select t.name, t.object_id from sys.tables as t where {where}",
                "select t.name as table_name, c.name from sys.index_columns as ic "
                "inner join sys.columns as c on c.object_id = ic.object_id "
                "and c.column_id = ic.column_id "
                "inner join sys.tables as t on t.object_id = ic.object_id "
                f"where {where} and ic.data_clustering_ordinal > 0 "
                "order by t.name, ic.data_clustering_ordinal",
                "select t.name as table_name, k.type from sys.key_constraints as k "
                "inner join sys.tables as t on t.object_id = k.parent_object_id "
                f"where {where} order by t.name, k.name",
                "select t.name as table_name, c.name from sys.columns as c "
                "inner join sys.tables as t on t.object_id = c.object_id "
                f"where {where} and c.is_identity = 1",
                rows("Keyed", True),
                rows("Plain", False),
                f"select count(*) as n, max([LoadTick]) as tick from [{SCHEMA}].[Ticking]",
                "select v.object_id, "
                "convert(varchar(30), v.create_date, 126) as created "
                "from sys.views as v "
                f"where v.object_id = object_id(N'[{SCHEMA}].[{HOUSE_VIEW}]')",
                f"select count(*) as n from [{SCHEMA}].[{HOUSE_VIEW}]",
            ],
            target=WarehouseTarget(ItemRef(warehouse)),
        )
    )
    found = {
        str(row["name"]): {
            "object_id": int(row["object_id"]),
            "clustering": [],
            "constraints": [],
            "identity": [],
        }
        for row in tables
    }
    for row in clustering:
        found[str(row["table_name"])]["clustering"].append(str(row["name"]))
    for row in constraints:
        found[str(row["table_name"])]["constraints"].append(str(row["type"]).strip())
    for row in identity:
        found[str(row["table_name"])]["identity"].append(str(row["name"]))
    found["Keyed"]["rows"] = dict(keyed[0])
    found["Plain"]["rows"] = dict(plain[0])
    found["Ticking"]["rows"] = dict(ticking[0])
    return {"tables": found, "view": {**dict(view[0]), "n": regions[0]["n"]}}


def _catalogue_evidence(session, catalogue):
    from weaver.targets import ItemRef, WarehouseTarget

    items = f"(N'{LAKE.split('/')[1]}', N'{HOUSE.split('/')[1]}')"
    registry, state, dictionary = session.query_tsql_sets(
        [
            "select [Item name] as item, [Schema name] as s, [Object name] as o, "
            "[Object role] as role, [Signature] as signature, "
            "convert(varchar(30), [Build datetime], 126) as built "
            f"from [_].[Registry] where [Item name] in {items}",
            "select s.[Item name] as item, s.[Schema name] as s, "
            "s.[Object name] as o, s.[Result] as result, "
            "s.[Workflow ID] as workflow, "
            "convert(varchar(30), s.[Completed datetime], 126) as completed, "
            "convert(varchar(30), b.[Bookmark datetime], 126) as bookmark "
            "from [_].[LoadStatus] as s left join [_].[Bookmark] as b "
            "on b.[Item type] = s.[Item type] and b.[Item name] = s.[Item name] "
            "and b.[Schema name] = s.[Schema name] "
            "and b.[Object name] = s.[Object name] "
            f"where s.[Item name] in {items}",
            "select [Object name] as o, [Column set] as cluster_by "
            f"from [_].[KeyDictionary] where [Item name] in {items} "
            "and [Key type] = N'Cluster by'",
        ],
        target=WarehouseTarget(ItemRef(catalogue)),
    )

    def ordered(rows):
        return sorted(
            (dict(row) for row in rows), key=lambda r: json.dumps(r, default=str)
        )

    return {
        "registry": ordered(registry),
        "state": ordered(state),
        "dictionary": {row["o"]: row["cluster_by"] for row in dictionary},
    }


def _built(result):
    """A Build's outcome and each action it ran, less its gates."""

    return {
        "succeeded": bool(result.succeeded),
        "actions": [
            {
                "id": action.action_id,
                "object": action.resource_node_id,
                "executor": action.executor,
                "status": action.status,
                "seconds": action.duration_seconds,
                "details": action.details,
                "error": action.error_message,
            }
            for action in result.installation_report.action_results()
            if action.executor != "completion_gate"
        ],
    }


def _loaded(result):
    """A load's outcome, and what each node it ran reported."""

    nodes = {}
    for node in result.to_mapping()["nodes"]:
        rows = node.get("rows") or {}
        nodes[str(node["logical_id"] or node["node_id"])] = {
            "kind": node["primitive_kind"],
            "status": node["status"],
            "repaired": rows.get("repaired"),
            "repair_error": rows.get("repair_error"),
            "codes": [
                message.get("code")
                for message in node["messages"]
                if isinstance(message, dict)
            ],
            "started": node["started_at"],
            "finished": node["finished_at"],
        }
    return {"succeeded": bool(result.succeeded), "nodes": nodes}


def run(session, *, position, root, lakehouse, warehouse, catalogue, observe_lake):
    """Drive the journey from ``position``; return what each state held.

    ``observe_lake`` reads the Lakehouse where Spark is, in one submission
    (:func:`lake_evidence`).
    """

    import weaver

    items = [f"{LAKE}=Lakehouse/{lakehouse}", f"{HOUSE}=Warehouse/{warehouse}"]
    seen = {"position": position, "seconds": {}}

    def timed(label, operation):
        started = time.monotonic()
        result = operation()
        seen["seconds"][label] = round(time.monotonic() - started, 1)
        return result

    def build(label):
        result = timed(
            label, lambda: weaver.build(str(root), items=items, session=session)
        )
        return _built(result)

    def load(label):
        return _loaded(
            timed(label, lambda: weaver.load([LAKE, HOUSE], session=session))
        )

    def observe():
        return {
            "lake": observe_lake(),
            "house": _house_evidence(session, warehouse),
            "catalogue": _catalogue_evidence(session, catalogue),
        }

    write_project(root, clustered=False)
    seen["build"] = build("build")
    seen["load"] = load("load")
    seen["settled"] = observe()

    write_project(root, clustered=True)
    preview = weaver.build(str(root), items=items, session=session, dry_run=True)
    seen["preview"] = str(preview)
    seen["cluster"] = build("cluster")
    seen["recorded"] = observe()
    stale = weaver.load([LAKE, HOUSE], stale=True, dry_run=True, session=session)
    seen["stale"] = [str(node.logical_id) for node in stale.nodes]

    seen["repair"] = load("repair")
    seen["clustered"] = observe()
    seen["reload"] = load("reload")
    seen["reloaded"] = observe()

    seen["again"] = build("again")
    return _plain(seen)


# --- what both positions are held to --------------------------------------------------

#: What the dry run says of each Table's next load, on each engine.
NEXT_LOAD = {
    "PyOrder": "clustered by OrderDate, Region at its next load; content kept",
    "SqlOrder": "clustered by OrderDate at its next load; content kept",
    "Keyed": (
        "copied into a table clustered by OrderDate, Region at its next load; "
        "content kept"
    ),
    "Plain": "copied into a table clustered by OrderDate at its next load; content kept",
    "Ticking": "copied into a table clustered by OrderId at its next load; content kept",
}


def _reported(load, name):
    """The one load node of ``Sales.<name>``, apart from the barriers behind it."""

    found = [
        node
        for key, node in load["nodes"].items()
        if key.endswith(f"{SCHEMA}.{name}")
        and node["kind"] not in ("onelake_publication", "endpoint_refresh")
    ]
    assert len(found) == 1, (name, sorted(load["nodes"]))
    return found[0]


def assert_journey(seen):
    settled, recorded, clustered, reloaded = (
        seen["settled"],
        seen["recorded"],
        seen["clustered"],
        seen["reloaded"],
    )
    for label in ("build", "cluster", "again"):
        failed = [a for a in seen[label]["actions"] if a["status"] != "succeeded"]
        assert seen[label]["succeeded"] and not failed, (label, failed)
    for label in ("load", "repair", "reload"):
        failed = {
            key: node
            for key, node in seen[label]["nodes"].items()
            if node["status"] != "succeeded"
        }
        assert seen[label]["succeeded"] and not failed, (label, failed)

    # 1. Built and loaded: every Table holds its rows and none is clustered.
    for name in LAKE_TABLES:
        assert settled["lake"]["tables"][name]["clustering"] == [], name
        assert settled["lake"]["tables"][name]["rows"][0] == ROWS, name
    for name in HOUSE_TABLES:
        assert settled["house"]["tables"][name]["clustering"] == [], name
        assert settled["house"]["tables"][name]["rows"]["n"] == ROWS, name
    assert settled["house"]["tables"]["Keyed"]["rows"]["keys"] == ROWS
    assert settled["house"]["tables"]["Keyed"]["constraints"] == ["PK"]
    assert settled["house"]["tables"]["Plain"]["constraints"] == []
    assert settled["catalogue"]["dictionary"] == {}
    assert not [n for n in seen["load"]["nodes"].values() if n["repaired"]]
    # The Lakehouse copy holds what its Warehouse source holds.
    ticked = settled["house"]["tables"]["Ticking"]["rows"]["tick"]
    assert settled["lake"]["ticking"] == [ROWS, ticked]

    # 2. The dry run says what each Table's next load will do, and the Build
    # writes the catalogue and nothing else.
    for name, said in NEXT_LOAD.items():
        assert said in seen["preview"], (name, seen["preview"])
    assert [a["id"] for a in seen["cluster"]["actions"]] == ["publish-catalogue"]
    assert recorded["catalogue"]["dictionary"] == {
        name: ", ".join(columns) for name, columns in CLUSTERED.items()
    }
    # No Table, View, Registry row, load state or Bookmark moved, and there is
    # nothing to load.
    assert recorded["lake"] == settled["lake"]
    assert recorded["house"] == settled["house"]
    assert recorded["catalogue"]["registry"] == settled["catalogue"]["registry"]
    assert recorded["catalogue"]["state"] == settled["catalogue"]["state"]
    assert len(settled["catalogue"]["state"]) >= 8, settled["catalogue"]["state"]
    assert seen["stale"] == [], seen["stale"]

    # 3. The load clusters each Table before it loads it, and says so.
    for name in CLUSTERED:
        node = _reported(seen["repair"], name)
        assert node["repaired"] == "clustering", (name, node)
        assert node["repair_error"] is None, (name, node)
        assert "load_repaired" in node["codes"], (name, node)
    for name in LAKE_TABLES:
        before, after = (
            settled["lake"]["tables"][name],
            clustered["lake"]["tables"][name],
        )
        assert after["clustering"] == CLUSTERED[name], name
        assert after["rows"][0] == ROWS, name
        added = after["operations"][len(before["operations"]) :]
        assert added[0] == "CLUSTER BY", added
    for name in HOUSE_TABLES:
        before = settled["house"]["tables"][name]
        after = clustered["house"]["tables"][name]
        assert after["clustering"] == CLUSTERED[name], name
        assert after["rows"]["n"] == ROWS, name
        # A Warehouse clusters a table by copying it: the copy is a new object
        # with the key and the identity column the table had.
        assert after["object_id"] != before["object_id"], name
        assert after["constraints"] == before["constraints"], name
        assert after["identity"] == before["identity"], name
    # Every identity value survived the copy and the load that followed it.
    keyed = clustered["house"]["tables"]["Keyed"]
    assert keyed["identity"] == ["OrderKey"]
    for count in ("keys", "key_sum", "chk"):
        held = settled["house"]["tables"]["Keyed"]["rows"][count]
        assert keyed["rows"][count] == held, count
    # Both Views read the Tables they read, without being built again.
    assert clustered["lake"]["view"] == settled["lake"]["view"]
    assert clustered["house"]["view"] == settled["house"]["view"]
    assert settled["lake"]["view"]["rows"] == settled["house"]["view"]["n"] == 7
    # The Lakehouse copy read the rows its source's load wrote after the swap.
    ticked_again = clustered["house"]["tables"]["Ticking"]["rows"]["tick"]
    assert ticked_again > ticked
    assert clustered["lake"]["ticking"] == [ROWS, ticked_again]
    assert clustered["catalogue"]["registry"] == settled["catalogue"]["registry"]
    assert clustered["catalogue"]["dictionary"] == recorded["catalogue"]["dictionary"]

    # 4. A second load repairs nothing: no Table is copied or clustered again.
    assert not [
        node
        for node in seen["reload"]["nodes"].values()
        if node["repaired"] or node["repair_error"]
    ]
    for name in LAKE_TABLES:
        assert reloaded["lake"]["tables"][name]["clustering"] == CLUSTERED[name]
        added = reloaded["lake"]["tables"][name]["operations"][
            len(clustered["lake"]["tables"][name]["operations"]) :
        ]
        assert "CLUSTER BY" not in added, (name, added)
    for name in HOUSE_TABLES:
        after = reloaded["house"]["tables"][name]
        assert after["clustering"] == CLUSTERED[name], name
        assert after["object_id"] == clustered["house"]["tables"][name]["object_id"]
    assert reloaded["lake"]["ticking"] == [
        ROWS,
        reloaded["house"]["tables"]["Ticking"]["rows"]["tick"],
    ]

    # 5. Unchanged: nothing is planned.
    assert seen["again"]["actions"] == [], seen["again"]["actions"]


def times(seen) -> dict:
    """The elapsed seconds of each operation, and each node of the repairing load."""

    return {
        "position": seen["position"],
        **seen["seconds"],
        "repair": {
            key: {name: node[name] for name in ("kind", "started", "finished")}
            for key, node in seen["repair"]["nodes"].items()
        },
    }
