"""``Cluster by`` added to installed Tables, as three whole Builds.

:func:`run` is given a Session and drives the public operations over one
project: the four Tables whose clustering path differs, and a View on each
engine reading one of them.

.. code-block:: text

    Lakehouse   Sales.PyOrder    Python, declared schema, primary key
                Sales.SqlOrder   Spark SQL, inferred schema
                Sales.OrderView  reads Sales.PyOrder
    Warehouse   Sales.Keyed      T-SQL, primary key and identity column
                Sales.Plain      T-SQL, inferred schema, no primary key
                Sales.KeyedView  reads Sales.Keyed

    1  Build and Load       nothing is clustered
    2  add Cluster by       each Table is clustered in place; nothing else moves
    3  Build, unchanged     nothing is planned and nothing is written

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
}
LAKE_TABLES = ("PyOrder", "SqlOrder")
HOUSE_TABLES = ("Keyed", "Plain")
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
        house / f"{SCHEMA}.Keyed.sql": _keyed(clustered),
        house / f"{SCHEMA}.Plain.sql": _plain_orders(clustered),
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
    return {
        "tables": tables,
        "view": {"created": created, "rows": int(regions[0]["n"])},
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
    tables, clustering, constraints, identity, keyed, plain, view, regions = (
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
            "select [Item name] as item, [Object name] as o, "
            "[Cluster by] as cluster_by, "
            "convert(varchar(30), [Row update datetime], 126) as updated "
            f"from [_].[TableDictionary] where [Item name] in {items}",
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
        "dictionary": {
            row["o"]: [row["cluster_by"], row["updated"]] for row in dictionary
        },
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


def run(session, *, position, root, lakehouse, warehouse, catalogue, observe_lake):
    """Drive the three Builds from ``position``; return what each state held.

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

    def observe():
        return {
            "lake": observe_lake(),
            "house": _house_evidence(session, warehouse),
            "catalogue": _catalogue_evidence(session, catalogue),
        }

    write_project(root, clustered=False)
    seen["build"] = build("build")
    loaded = timed("load", lambda: weaver.load([LAKE, HOUSE], session=session))
    seen["loaded"] = bool(loaded.succeeded)
    seen["settled"] = observe()

    write_project(root, clustered=True)
    seen["cluster"] = build("cluster")
    seen["clustered"] = observe()
    stale = weaver.load([LAKE, HOUSE], stale=True, dry_run=True, session=session)
    seen["stale"] = [node.logical_id for node in stale.nodes]

    seen["again"] = build("again")
    seen["unchanged"] = observe()
    return _plain(seen)


# --- what both positions are held to --------------------------------------------------


def assert_journey(seen):
    settled, clustered, unchanged = (
        seen["settled"],
        seen["clustered"],
        seen["unchanged"],
    )
    for label in ("build", "cluster", "again"):
        failed = [a for a in seen[label]["actions"] if a["status"] != "succeeded"]
        assert seen[label]["succeeded"] and not failed, (label, failed)
    assert seen["loaded"]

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
    assert {v[0] for v in settled["catalogue"]["dictionary"].values()} == {None}

    # 2. The Build is one cluster_table action and one record for each Table.
    ran = sorted(action["id"] for action in seen["cluster"]["actions"])
    assert len(ran) == 8, ran
    assert [name for name in ran if not name.startswith("record-")] == sorted(
        f"cluster-{item.replace('/', '--')}--{area}{SCHEMA}.{name}"
        for item, area, names in (
            (LAKE, "Tables--", LAKE_TABLES),
            (HOUSE, "", HOUSE_TABLES),
        )
        for name in names
    ), ran
    assert all(name.startswith(("cluster-", "record-clustering-")) for name in ran), ran

    # Each Table is clustered as declared, with the rows it had.
    for name in LAKE_TABLES:
        before, after = (
            settled["lake"]["tables"][name],
            clustered["lake"]["tables"][name],
        )
        assert after["clustering"] == CLUSTERED[name], name
        assert after["rows"] == before["rows"], name
        added = after["operations"][len(before["operations"]) :]
        assert added[0] == "CLUSTER BY" and set(added[1:]) <= {"OPTIMIZE"}, added
    for name in HOUSE_TABLES:
        before = settled["house"]["tables"][name]
        after = clustered["house"]["tables"][name]
        assert after["clustering"] == CLUSTERED[name], name
        assert after["rows"] == before["rows"], name
        # A Warehouse clusters a table by copying it: the copy is a new object
        # with the key, the identity column and every identity value it had.
        assert after["object_id"] != before["object_id"], name
        assert after["constraints"] == before["constraints"], name
        assert after["identity"] == before["identity"], name
    assert clustered["house"]["tables"]["Keyed"]["identity"] == ["OrderKey"]

    # Nothing else moved: every Registry row, every load state and Bookmark,
    # and both Views are what they were, and there is nothing to load.
    assert clustered["catalogue"]["registry"] == settled["catalogue"]["registry"]
    assert clustered["catalogue"]["state"] == settled["catalogue"]["state"]
    assert len(settled["catalogue"]["state"]) >= 6, settled["catalogue"]["state"]
    assert clustered["lake"]["view"] == settled["lake"]["view"]
    assert clustered["house"]["view"] == settled["house"]["view"]
    assert settled["lake"]["view"]["rows"] == settled["house"]["view"]["n"] == 7
    assert seen["stale"] == [], seen["stale"]
    recorded = {
        name: value[0] for name, value in clustered["catalogue"]["dictionary"].items()
    }
    assert {name: recorded[name] for name in CLUSTERED} == {
        name: ", ".join(columns) for name, columns in CLUSTERED.items()
    }
    assert recorded[LAKE_VIEW] is None and recorded[HOUSE_VIEW] is None

    # 3. Unchanged: nothing is planned, and nothing was written anywhere.
    assert seen["again"]["actions"] == [], seen["again"]["actions"]
    assert unchanged == clustered


def times(seen) -> dict:
    """The elapsed seconds of each operation and each ``cluster_table`` action."""

    return {
        "position": seen["position"],
        **seen["seconds"],
        "cluster_table": {
            action["object"]: {
                "seconds": action["seconds"],
                **{
                    key: value
                    for key, value in (action["details"] or {}).items()
                    if key.endswith("_seconds") or key == "optimised"
                },
            }
            for action in seen["cluster"]["actions"]
            if action["id"].startswith("cluster-")
        },
    }
