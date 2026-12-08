"""Clustering at creation, and a Lakehouse load's repair, as one scenario.

:func:`run_lakehouse` and :func:`run_warehouse` are given a Session and
execute real Build actions through ``execute_install_action``: tables created
clustered, by each route. A desktop calls them with its ``ConsoleSession``;
Fabric is sent this module's source and calls them with a ``NotebookSession``.
It imports only Weaver and the standard library, so both positions run the
same code and are held to the same expectations (:func:`assert_lakehouse`,
:func:`assert_warehouse`).

A load repairs a Lakehouse Table's clustering where Spark is, so Fabric's run
is also handed its Spark session and calls
``weaver.runtime.clustering.reconcile_clustering`` on tables that keep their
rows while gaining, changing and losing their clustering. A Warehouse load's
repair is ``_.[Reconcile keys]``, proven in
``tests/fabric/test_key_reconciliation_primitive.py``.

Every table is small and named for the position that made it, so the two
positions share one schema in the suite's fixed items.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace

SCHEMA = "WeaverClusterBy"
ROWS = 500
LIVE = "9999-12-31 23:59:59.999999"
WIDE = 40

# --- Lakehouse ----------------------------------------------------------------------

LAKE_COLUMNS = {"OrderId": "bigint", "OrderDate": "date", "Region": "string"}


def lake_document(name, cluster_by=None, *, columns=None, protocol=""):
    from weaver.declaration.model import LAKEHOUSE
    from weaver.declaration.source import read_source_document

    columns = columns or LAKE_COLUMNS
    header = f"Cluster by: {', '.join(cluster_by)}\n" if cluster_by else ""
    schema = "".join(f"  {column}: {type_}\n" for column, type_ in columns.items())
    select = ", ".join(
        f"CAST(NULL AS {type_.upper()}) AS {column}"
        for column, type_ in columns.items()
    )
    return read_source_document(
        f"{SCHEMA}.{name}.sql",
        (
            f"/*\nTable ID: {SCHEMA}.{name}\nDescription: Clustering.\n"
            f"Lineage: Inline.\nDependencies: []\n{header}{protocol}"
            f"Schema:\n{schema}*/\nSELECT {select};\n"
        ).encode(),
        LAKEHOUSE,
    )


def wide_columns():
    columns = {f"C{n:02d}": "int" for n in range(1, WIDE + 1)}
    # Delta keeps no minimum and maximum for a boolean, so it cannot be named
    # among the columns it gathers statistics for.
    columns["C03"] = "boolean"
    return columns


def _action(name, kind, executor, payload):
    from weaver.build_bundle.models import InstallAction

    return InstallAction(
        id=name,
        kind=kind,
        executor=executor,
        resource_node_id=None,
        payload=f"payload/{name}",
        payload_sha256=hashlib.sha256(payload).hexdigest(),
    )


def _outcome(result):
    return {
        "status": result.status,
        "details": result.details,
        "error": result.error_message,
    }


def _plain(value):
    return json.loads(json.dumps(value, default=str))


def _decoded(value):
    """A collection as a Session returned it: itself, or its JSON text."""

    return json.loads(value) if isinstance(value, str) else value


def _parameters(row):
    return dict(_decoded(row.get("operationParameters")) or {})


def run_lakehouse(session, workspace, *, position, lakehouse, native_spark=None):
    """Create this position's Lakehouse tables clustered; return what was seen.

    Given ``native_spark``, also repair the clustering of tables that hold rows, as a
    load does before it reads or writes.
    """

    from weaver.build_bundle import execute_install_action
    from weaver.build_bundle.executors.base import InstallationContext, ResolvedTarget
    from weaver.build_bundle.in_place import VERIFY_TABLE
    from weaver.build_bundle.installer import MutationBindings
    from weaver.mutation.targets import BoundTarget
    from weaver.targets import ItemRef

    installer = MutationBindings(session).bind(workspace)
    resolver = installer.resolver
    item = ItemRef(lakehouse)
    destination = resolver.spark_destination(item)
    target = ResolvedTarget(
        bound=BoundTarget(
            id="lakehouse", kind="lakehouse", item_id=lakehouse, item_name=lakehouse
        ),
        lakehouse=item,
        location=resolver.lakehouse_spark_location(item),
        destination=destination,
    )
    sql = installer.spark_sql()
    direct = InstallationContext(
        create_delta_table=installer.delta_table_creator(),
        create_direct_delta_table=installer.direct_delta_table_creator(),
        spark_sql=sql,
        spark_sql_batch=installer.spark_sql_batch(),
        resolver=resolver,
        store=installer.store,
        target=target,
        targets={target.bound.id: target},
    )
    spark = replace(direct, create_direct_delta_table=None)

    def named(case):
        return f"{position}_{case}"

    def table(case):
        return destination.qualify(SCHEMA, named(case))

    def execute(case, document, *, kind="build_table", context=direct, label=None):
        payload = document.create_ddl(destination=destination).content.encode()
        result = execute_install_action(
            _action(label or named(case), kind, "spark_table", payload),
            payload,
            context=context,
        )
        return _outcome(result)

    def seed(case):
        sql(
            f"INSERT INTO {table(case)} (OrderId, OrderDate, Region, "
            "row_insert_datetime, row_update_datetime, row_delete_datetime) "
            "SELECT id, date_add(DATE'2024-01-01', CAST(id % 300 AS INT)), "
            "concat('R', id % 7), current_timestamp(), current_timestamp(), "
            f"TIMESTAMP'{LIVE}' FROM range({ROWS})",
            exact_case=True,
        )

    def observe(case):
        qualified = table(case)
        detail = dict(sql(f"DESCRIBE DETAIL {qualified}", exact_case=True)[0])
        history = sql(f"DESCRIBE HISTORY {qualified}", exact_case=True)
        rows = None
        if case not in ("wide", "widen"):
            rows = dict(
                sql(
                    "SELECT count(*) AS n, "
                    "sum(xxhash64(OrderId, OrderDate, Region)) AS h "
                    f"FROM {qualified}",
                    exact_case=True,
                )[0]
            )
        return _plain(
            {
                # Delta quotes a name that needs it; none of these does.
                "clustering": _decoded(detail.get("clusteringColumns")) or [],
                "reader": detail.get("minReaderVersion"),
                "writer": detail.get("minWriterVersion"),
                "properties": _decoded(detail.get("properties")) or {},
                "version": max(int(row["version"]) for row in history),
                "operations": [
                    [row["operation"], _parameters(row).get("isFull")]
                    for row in sorted(history, key=lambda row: int(row["version"]))
                ],
                "rows": rows,
            }
        )

    cases = (
        "direct",
        "spark",
        "wide",
        "widen",
        "plain",
        "gain",
        "change",
        "lose",
        "same",
        "absent",
    )
    sql(
        f"CREATE SCHEMA IF NOT EXISTS {destination.qualified_schema(SCHEMA)}",
        exact_case=True,
    )
    for case in cases:
        sql(f"DROP TABLE IF EXISTS {table(case)}", exact_case=True)

    audited = ["OrderDate", "Row delete datetime"]
    seen = {
        "created": {},
        "before": {},
        "repaired": {},
        "after": {},
        "in_place": native_spark is not None,
    }
    seen["created"]["direct"] = execute(
        "direct", lake_document(named("direct"), audited)
    )
    seen["created"]["spark"] = execute(
        "spark", lake_document(named("spark"), audited), context=spark
    )
    seen["created"]["wide"] = execute(
        "wide", lake_document(named("wide"), ["C40"], columns=wide_columns())
    )
    seen["created"]["widen"] = execute(
        "widen", lake_document(named("widen"), ["C39"], columns=wide_columns())
    )
    seen["created"]["plain"] = execute("plain", lake_document(named("plain")))
    seen["created"]["gain"] = execute("gain", lake_document(named("gain")))
    for case in ("change", "lose", "same", "absent"):
        seen["created"][case] = execute(case, lake_document(named(case), ["OrderDate"]))
    # A clustered Table whose statistics property is set takes a write.
    values = ", ".join("true" if n == 3 else str(n) for n in range(1, WIDE + 1))
    sql(
        f"INSERT INTO {table('wide')} ({', '.join(wide_columns())}, "
        "row_insert_datetime, row_update_datetime, row_delete_datetime) "
        f"SELECT {values}, current_timestamp(), current_timestamp(), "
        f"TIMESTAMP'{LIVE}'",
        exact_case=True,
    )
    kept = ("gain", "change", "lose", "same", "absent")
    for case in kept:
        seed(case)
    for case in (*kept, "widen"):
        seen["before"][case] = observe(case)

    if native_spark is not None:
        from weaver.runtime.clustering import reconcile_clustering

        # What each Table's ``Cluster by`` row holds when its load starts. The
        # statistics property changes under a clustered Table where it moves
        # from one column beyond Delta's first 32 to another.
        recorded = {
            "gain": ["OrderDate"],
            "change": ["Region"],
            "lose": [],
            "same": ["OrderDate"],
            "absent": ["Missing"],
            "widen": ["C40"],
        }
        for case, cluster_by in recorded.items():
            seen["repaired"][case] = list(
                reconcile_clustering(native_spark, table(case), cluster_by)
            )
    # The shape check of a clustered Table whose document declares the
    # protocol it was created with.
    seen["verified"] = execute(
        "same",
        lake_document(
            named("same"),
            ["OrderDate"],
            protocol="Delta minReaderVersion: 3\nDelta minWriterVersion: 7\n",
        ),
        kind=VERIFY_TABLE,
        label=f"verify-{named('same')}",
    )
    for case in cases:
        seen["after"][case] = observe(case)
    for case in cases:
        sql(f"DROP TABLE IF EXISTS {table(case)}", exact_case=True)
    return _plain(seen)


def assert_lakehouse(seen):
    created, before, repaired, after = (
        seen["created"],
        seen["before"],
        seen["repaired"],
        seen["after"],
    )
    failed = {
        name: one["error"]
        for name, one in created.items()
        if one["status"] != "succeeded"
    }
    assert not failed, failed

    def operations(case):
        return [name for name, _full in after[case]["operations"]]

    # Created clustered, by either route, on the physical column names.
    for route in ("direct", "spark"):
        assert after[route]["clustering"] == ["OrderDate", "row_delete_datetime"], route
        assert created[route]["details"]["cluster_by"] == [
            "OrderDate",
            "row_delete_datetime",
        ]
    # The direct route commits the profile it verified, a create and the
    # features it adds, and clustering follows as a commit of its own. The
    # Spark route's builder commits once.
    assert operations("direct") == ["CREATE TABLE", "ADD FEATURE", "CLUSTER BY"]
    assert operations("spark") == ["CREATE TABLE", "CLUSTER BY"]
    assert after["plain"]["clustering"] == []
    assert operations("plain") == ["CREATE TABLE", "ADD FEATURE"]

    # A clustering column beyond Delta's first 32 is named for statistics,
    # with the leading columns Delta gathers them for, and takes a write.
    assert after["wide"]["clustering"] == ["C40"]
    stats = after["wide"]["properties"]["delta.dataSkippingStatsColumns"]
    leading = [f"`C{n:02d}`" for n in range(1, 33) if n != 3]
    assert stats.split(",") == [*leading, "`C40`"]
    assert operations("wide")[-1] == "WRITE"

    assert seen["verified"]["status"] == "succeeded", seen["verified"]["error"]
    if not seen["in_place"]:
        assert repaired == {}
        return

    # The property never leaves out a column the Table is clustered by, so
    # the clustering is removed before it changes.
    assert before["widen"]["clustering"] == ["C39"]
    assert after["widen"]["clustering"] == ["C40"]
    assert repaired["widen"] == ["clustering", None]
    stats = after["widen"]["properties"]["delta.dataSkippingStatsColumns"]
    assert stats.split(",") == [*leading, "`C40`"]
    changed = after["widen"]["operations"][before["widen"]["version"] + 1 :]
    assert [name for name, _full in changed[:3]] == [
        "CLUSTER BY",
        "SET TBLPROPERTIES",
        "CLUSTER BY",
    ]

    # In place: the rows are the same before and after.
    for case in ("gain", "change", "lose", "same", "absent"):
        assert before[case]["rows"]["n"] == ROWS
        assert after[case]["rows"] == before[case]["rows"], case

    def since(case):
        return after[case]["operations"][before[case]["version"] + 1 :]

    assert before["gain"]["clustering"] == []
    assert after["gain"]["clustering"] == ["OrderDate"]
    assert repaired["gain"] == ["clustering", None]
    # One plain OPTIMIZE follows, which commits only where it rewrote a file.
    assert since("gain")[0] == ["CLUSTER BY", None]
    assert since("gain")[1:] in ([], [["OPTIMIZE", "false"]])

    # Already clustered by other columns: only a full OPTIMIZE re-lays it.
    assert before["change"]["clustering"] == ["OrderDate"]
    assert after["change"]["clustering"] == ["Region"]
    assert repaired["change"] == ["clustering", None]
    assert since("change") == [["CLUSTER BY", None], ["OPTIMIZE", "true"]]

    assert after["lose"]["clustering"] == []
    assert repaired["lose"] == ["clustering", None]
    assert since("lose") == [["CLUSTER BY", None]]

    # Recorded and physical agree: one read, and no commit.
    assert repaired["same"] == [None, None]
    assert after["same"]["version"] == before["same"]["version"]
    assert after["same"]["clustering"] == ["OrderDate"]

    # A column the Table lacks is reported, and the Table is left as it was.
    assert repaired["absent"][0] is None
    assert "it has no column Missing" in repaired["absent"][1]
    assert after["absent"]["version"] == before["absent"]["version"]
    assert after["absent"]["clustering"] == ["OrderDate"]


# --- Warehouse ----------------------------------------------------------------------

WAREHOUSE_SELECT = (
    "select cast(1 as int) as OrderId, cast(null as date) as OrderDate, "
    "cast(null as varchar(20)) as Region"
)


def warehouse_document(
    name, cluster_by=None, *, declared=True, key="OrderId", select=WAREHOUSE_SELECT
):
    from weaver.declaration.model import WAREHOUSE
    from weaver.declaration.source import read_source_document

    header = f"Cluster by: {', '.join(cluster_by)}\n" if cluster_by else ""
    schema = (
        "Schema:\n  OrderId: int\n  OrderDate: date\n  Region: varchar(20)\n"
        if declared
        else ""
    )
    return read_source_document(
        f"{SCHEMA}.{name}.sql",
        (
            f"/*\nTable ID: {SCHEMA}.{name}\nDescription: Clustering.\n"
            f"Lineage: Inline.\nDependencies: []\nPrimary key: {key}\n"
            f"Identity: OrderKey\n{header}{schema}*/\n{select}\n"
        ).encode(),
        WAREHOUSE,
    )


def run_warehouse(session, workspace, *, position, warehouse):
    """Create this position's Warehouse tables clustered; return what was seen."""

    from weaver.build_bundle import execute_install_action
    from weaver.build_bundle.executors.base import InstallationContext, ResolvedTarget
    from weaver.build_bundle.in_place import VERIFY_TABLE, warehouse_shape_check
    from weaver.build_bundle.installer import MutationBindings
    from weaver.mutation.targets import BoundTarget
    from weaver.targets import ItemRef

    installer = MutationBindings(session).bind(workspace)
    bound = BoundTarget(
        id="warehouse", kind="warehouse", item_id=warehouse, item_name=warehouse
    )
    target = ResolvedTarget(bound=bound, lakehouse=ItemRef(warehouse))
    executor = installer.sql_for(bound)
    context = InstallationContext(
        resolver=installer.resolver,
        store=installer.store,
        target=target,
        sql=executor,
        targets={bound.id: target},
    )

    def named(case):
        return f"{position}_{case}"

    def table(case):
        return f"[{SCHEMA}].[{named(case)}]"

    def script(label, kind, text):
        payload = text.encode()
        return _outcome(
            execute_install_action(
                _action(label, kind, "tsql", payload), payload, context=context
            )
        )

    def create(case, document):
        return script(named(case), "build_table", document.create_ddl().content)

    def clustering():
        """What each of this position's tables is clustered by."""

        like = named("").replace("_", "[_]") + "%"
        where = f"t.schema_id = schema_id(N'{SCHEMA}') and t.name like N'{like}'"
        found = {
            str(row["name"]): []
            for row in executor.query(
                f"select t.name from sys.tables as t where {where}"
            )
        }
        for row in executor.query(
            "select t.name as table_name, c.name from sys.index_columns as ic "
            "inner join sys.columns as c on c.object_id = ic.object_id "
            "and c.column_id = ic.column_id "
            "inner join sys.tables as t on t.object_id = ic.object_id "
            f"where {where} and ic.data_clustering_ordinal > 0 "
            "order by t.name, ic.data_clustering_ordinal"
        ):
            found[str(row["table_name"])].append(str(row["name"]))
        return found

    cases = ("declared", "inferred", "refused", "plain")
    executor.execute_script(
        f"if schema_id(N'{SCHEMA}') is null exec(N'create schema [{SCHEMA}]');"
    )

    def clear():
        for case in cases:
            executor.execute_script(f"drop table if exists {table(case)};")

    clear()
    flagged = WAREHOUSE_SELECT + ", cast(0 as bit) as Flag"
    seen = {"created": {}}
    seen["created"]["declared"] = create(
        "declared", warehouse_document(named("declared"), ["OrderDate", "Region"])
    )
    seen["created"]["inferred"] = create(
        "inferred",
        warehouse_document(
            named("inferred"),
            ["OrderDate", "Row delete datetime"],
            declared=False,
            select=flagged,
        ),
    )
    seen["refused"] = create(
        "refused",
        warehouse_document(named("refused"), ["Flag"], declared=False, select=flagged),
    )
    seen["created"]["plain"] = create("plain", warehouse_document(named("plain")))
    # The shape check creates its scratch table clustered, and still passes.
    seen["verified"] = script(
        f"verify-{named('declared')}",
        VERIFY_TABLE,
        warehouse_shape_check(
            warehouse_document(named("declared"), ["OrderDate", "Region"])
        ),
    )
    seen["clustering"] = clustering()
    clear()
    return _plain(seen)


def assert_warehouse(seen, *, position):
    def named(case):
        return f"{position}_{case}"

    created, clustering = seen["created"], seen["clustering"]
    failed = {
        name: one["error"]
        for name, one in created.items()
        if one["status"] != "succeeded"
    }
    assert not failed, failed

    # Created clustered, from a declared and from an inferred shape.
    assert clustering[named("declared")] == ["OrderDate", "Region"]
    assert clustering[named("inferred")] == ["OrderDate", "Row delete datetime"]
    assert clustering[named("plain")] == []
    # An inferred bit column is refused before the create, in Weaver's words.
    assert seen["refused"]["status"] == "failed"
    assert (
        "Cluster by names Flag, and a Warehouse cannot cluster by its type, bit"
        in seen["refused"]["error"]
    )
    assert named("refused") not in clustering
    assert seen["verified"]["status"] == "succeeded", seen["verified"]["error"]
