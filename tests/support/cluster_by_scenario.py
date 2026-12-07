"""Clustering at creation and in place, on both engines, as one scenario.

:func:`run_lakehouse` and :func:`run_warehouse` are given a Session and
execute real Build actions through ``execute_install_action``: tables created
clustered, and tables that keep their rows gaining, changing and losing their
clustering. A desktop calls them with its ``ConsoleSession``; Fabric is sent
this module's source and calls them with a ``NotebookSession``. It imports
only Weaver and the standard library, so both positions run the same code and
are held to the same expectations (:func:`assert_lakehouse`,
:func:`assert_warehouse`).

Every table is small and named for the position that made it, so the two
positions share one schema in the suite's fixed items.
"""

from __future__ import annotations

import hashlib
import json
import time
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


def run_lakehouse(session, workspace, *, position, lakehouse):
    """Create and re-cluster this position's Lakehouse tables; return what was seen."""

    from weaver.build_bundle import execute_install_action
    from weaver.build_bundle.executors.base import InstallationContext, ResolvedTarget
    from weaver.build_bundle.in_place import CLUSTER_TABLE, VERIFY_TABLE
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
    )
    sql(
        f"CREATE SCHEMA IF NOT EXISTS {destination.qualified_schema(SCHEMA)}",
        exact_case=True,
    )
    for case in cases:
        sql(f"DROP TABLE IF EXISTS {table(case)}", exact_case=True)

    audited = ["OrderDate", "Row delete datetime"]
    seen = {"created": {}, "before": {}, "clustered": {}, "after": {}}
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
    for case in ("change", "lose", "same"):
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
    for case in ("gain", "change", "lose", "same"):
        seed(case)
    for case in ("gain", "change", "lose", "same", "widen"):
        seen["before"][case] = observe(case)

    declared = {
        "gain": ["OrderDate"],
        "change": ["Region"],
        "lose": [],
        "same": ["OrderDate"],
    }
    for case, cluster_by in declared.items():
        seen["clustered"][case] = execute(
            case,
            lake_document(named(case), cluster_by),
            kind=CLUSTER_TABLE,
            label=f"cluster-{named(case)}",
        )
    # Clustered by one column beyond Delta's first 32, then by another: the
    # statistics property changes under a clustered Table.
    seen["clustered"]["widen"] = execute(
        "widen",
        lake_document(named("widen"), ["C40"], columns=wide_columns()),
        kind=CLUSTER_TABLE,
        label=f"cluster-{named('widen')}",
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
    created, before, clustered, after = (
        seen["created"],
        seen["before"],
        seen["clustered"],
        seen["after"],
    )
    failed = {
        name: one["error"]
        for group in (created, clustered)
        for name, one in group.items()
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

    # The property never leaves out a column the Table is clustered by, so
    # the clustering is removed before it changes.
    assert before["widen"]["clustering"] == ["C39"]
    assert after["widen"]["clustering"] == ["C40"]
    stats = after["widen"]["properties"]["delta.dataSkippingStatsColumns"]
    assert stats.split(",") == [*leading, "`C40`"]
    changed = after["widen"]["operations"][before["widen"]["version"] + 1 :]
    assert [name for name, _full in changed[:3]] == [
        "CLUSTER BY",
        "SET TBLPROPERTIES",
        "CLUSTER BY",
    ]

    # In place: the rows are the same before and after.
    for case in ("gain", "change", "lose", "same"):
        assert before[case]["rows"]["n"] == ROWS
        assert after[case]["rows"] == before[case]["rows"], case

    def since(case):
        return after[case]["operations"][before[case]["version"] + 1 :]

    assert before["gain"]["clustering"] == []
    assert after["gain"]["clustering"] == ["OrderDate"]
    assert clustered["gain"]["details"]["clustering_changed"] is True
    # One plain OPTIMIZE follows, which commits only where it rewrote a file.
    assert clustered["gain"]["details"]["optimised"] == "OPTIMIZE"
    assert since("gain")[0] == ["CLUSTER BY", None]
    assert since("gain")[1:] in ([], [["OPTIMIZE", "false"]])

    # Already clustered by other columns: only a full OPTIMIZE re-lays it.
    assert before["change"]["clustering"] == ["OrderDate"]
    assert after["change"]["clustering"] == ["Region"]
    assert clustered["change"]["details"]["clustered_before"] == ["OrderDate"]
    assert clustered["change"]["details"]["optimised"] == "OPTIMIZE FULL"
    assert since("change") == [["CLUSTER BY", None], ["OPTIMIZE", "true"]]

    assert after["lose"]["clustering"] == []
    assert clustered["lose"]["details"]["optimised"] is None
    assert since("lose") == [["CLUSTER BY", None]]

    # Declared and physical agree: one read, and no commit.
    assert clustered["same"]["details"]["clustering_changed"] is False
    assert after["same"]["version"] == before["same"]["version"]
    assert after["same"]["clustering"] == ["OrderDate"]

    assert seen["verified"]["status"] == "succeeded", seen["verified"]["error"]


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
    """Create and re-cluster this position's Warehouse tables; return what was seen."""

    from weaver.build_bundle import execute_install_action
    from weaver.build_bundle.executors.base import InstallationContext, ResolvedTarget
    from weaver.build_bundle.in_place import (
        CLUSTER_TABLE,
        VERIFY_TABLE,
        warehouse_cluster_instruction,
        warehouse_shape_check,
    )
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

    def swap(case, document):
        payload = json.dumps(warehouse_cluster_instruction(document.document)).encode()
        action = _action(
            f"cluster-{named(case)}", CLUSTER_TABLE, "cluster_warehouse_table", payload
        )
        started = time.monotonic()
        outcome = _outcome(execute_install_action(action, payload, context=context))
        return {**outcome, "seconds": round(time.monotonic() - started, 1)}

    def seed(case):
        executor.execute_script(
            f"insert into {table(case)} ([OrderId], [OrderDate], [Region], "
            "[Row insert datetime], [Row update datetime], [Row delete datetime], "
            "[Row signature]) "
            "select value, dateadd(day, value % 300, cast('2024-01-01' as date)), "
            "concat('R', value % 7), sysutcdatetime(), sysutcdatetime(), "
            f"cast('{LIVE}' as datetime2(6)), "
            "convert(varbinary(32), hashbytes('SHA2_256', cast(value as varchar(20)))) "
            f"from generate_series(1, {ROWS});"
        )

    def rows(case):
        return dict(
            executor.query(
                "select count(*) as n, count(distinct [OrderKey]) as keys, "
                "sum(cast([OrderKey] as decimal(38, 0))) as key_sum, "
                "checksum_agg(checksum([OrderId], [OrderDate], [Region])) as chk "
                f"from {table(case)}"
            )[0]
        )

    def catalogue():
        """Each of this position's tables as the Warehouse's own catalogue has it."""

        like = named("").replace("_", "[_]") + "%"
        where = (
            f"t.schema_id = schema_id(N'{SCHEMA}') and (t.name like N'{like}' "
            "or t.name like N'weaver[_]%')"
        )
        found = {}
        for row in executor.query(
            f"select t.name, t.object_id from sys.tables as t where {where}"
        ):
            found[str(row["name"])] = {
                "object_id": int(row["object_id"]),
                "columns": [],
                "clustering": [],
                "constraints": [],
            }
        for row in executor.query(
            "select t.name as table_name, c.name, type_name(c.user_type_id) as type, "
            "c.max_length, c.[precision], c.scale, c.is_nullable, c.is_identity, "
            "c.collation_name from sys.columns as c "
            "inner join sys.tables as t on t.object_id = c.object_id "
            f"where {where} order by t.name, c.column_id"
        ):
            row = dict(row)
            found[str(row.pop("table_name"))]["columns"].append(row)
        for row in executor.query(
            "select t.name as table_name, c.name from sys.index_columns as ic "
            "inner join sys.columns as c on c.object_id = ic.object_id "
            "and c.column_id = ic.column_id "
            "inner join sys.tables as t on t.object_id = ic.object_id "
            f"where {where} and ic.data_clustering_ordinal > 0 "
            "order by t.name, ic.data_clustering_ordinal"
        ):
            found[str(row["table_name"])]["clustering"].append(str(row["name"]))
        for row in executor.query(
            "select t.name as table_name, k.name, k.type from sys.key_constraints as k "
            "inner join sys.tables as t on t.object_id = k.parent_object_id "
            f"where {where} order by t.name, k.name"
        ):
            found[str(row["table_name"])]["constraints"].append(
                [str(row["name"]), str(row["type"]).strip()]
            )
        return found

    cases = (
        "declared",
        "inferred",
        "refused",
        "gain",
        "change",
        "lose",
        "same",
        "rollback",
    )
    reader = f"[{SCHEMA}].[{named('gain_reader')}]"
    executor.execute_script(
        f"if schema_id(N'{SCHEMA}') is null exec(N'create schema [{SCHEMA}]');"
    )

    def clear():
        executor.execute_script(f"drop view if exists {reader};")
        for case in cases:
            executor.execute_script(f"drop table if exists {table(case)};")

    clear()
    flagged = WAREHOUSE_SELECT + ", cast(0 as bit) as Flag"
    seen = {"created": {}, "clustered": {}, "before_rows": {}, "after_rows": {}}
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
    seen["created"]["gain"] = create("gain", warehouse_document(named("gain")))
    seen["created"]["rollback"] = create(
        "rollback", warehouse_document(named("rollback"))
    )
    for case in ("change", "lose", "same"):
        seen["created"][case] = create(
            case, warehouse_document(named(case), ["OrderDate"])
        )
    kept = ("gain", "change", "lose", "same", "rollback")
    for case in kept:
        seed(case)
    executor.execute_script(
        f"create view {reader} as select [OrderId] from {table('gain')};"
    )
    for case in kept:
        seen["before_rows"][case] = rows(case)
    seen["before"] = catalogue()

    declared = {
        "gain": ["OrderDate"],
        "change": ["Region"],
        "lose": [],
        "same": ["OrderDate"],
    }
    for case, cluster_by in declared.items():
        seen["clustered"][case] = swap(
            case, warehouse_document(named(case), cluster_by)
        )
    # The key constraint is added last. Naming a column the table lacks fails
    # there, after the copy and both renames.
    seen["rolled_back"] = swap(
        "rollback",
        warehouse_document(
            named("rollback"), ["OrderDate"], declared=False, key="Missing"
        ),
    )
    # The shape check creates its scratch table clustered, and still passes.
    seen["verified"] = script(
        f"verify-{named('same')}",
        VERIFY_TABLE,
        warehouse_shape_check(warehouse_document(named("same"), ["OrderDate"])),
    )
    for case in kept:
        seen["after_rows"][case] = rows(case)
    seen["after"] = catalogue()
    seen["reader_rows"] = int(
        executor.query(f"select count(*) as n from {reader}")[0]["n"]
    )
    executor.execute_script(
        f"insert into {table('gain')} ([OrderId], [OrderDate], [Region], "
        "[Row insert datetime], [Row update datetime], [Row delete datetime], "
        "[Row signature]) values (0, null, 'new', sysutcdatetime(), sysutcdatetime(), "
        f"cast('{LIVE}' as datetime2(6)), convert(varbinary(32), hashbytes('SHA2_256', 'new')));"
    )
    seen["identity_after_insert"] = rows("gain")
    clear()
    return _plain(seen)


def assert_warehouse(seen, *, position):
    def named(case):
        return f"{position}_{case}"

    created, clustered = seen["created"], seen["clustered"]
    failed = {
        name: one["error"]
        for group in (created, clustered)
        for name, one in group.items()
        if one["status"] != "succeeded"
    }
    assert not failed, failed
    before, after = seen["before"], seen["after"]
    # A swapped table is back in OneLake, as another Delta table, before its
    # action ends; one already clustered as declared is only read.
    for case in ("gain", "change", "lose"):
        details = clustered[case]["details"]
        assert details["clustering_changed"], case
        assert details["published_after_seconds"] >= 0, case
    assert clustered["same"]["details"] == {
        "cluster_by": ["OrderDate"],
        "clustering_changed": False,
    }

    # Created clustered, from a declared and from an inferred shape.
    assert before[named("declared")]["clustering"] == ["OrderDate", "Region"]
    assert before[named("inferred")]["clustering"] == [
        "OrderDate",
        "Row delete datetime",
    ]
    assert before[named("gain")]["clustering"] == []
    # An inferred bit column is refused before the create, in Weaver's words.
    assert seen["refused"]["status"] == "failed"
    assert (
        "Cluster by names Flag, and a Warehouse cannot cluster by its type, bit"
        in seen["refused"]["error"]
    )
    assert named("refused") not in before

    # In place: every row, key and identity value survives the swap, and so
    # does each column as it was, with the key constraint added again.
    for case in ("gain", "change", "lose", "same", "rollback"):
        assert seen["before_rows"][case]["n"] == ROWS
        assert seen["before_rows"][case]["keys"] == ROWS
        assert seen["after_rows"][case] == seen["before_rows"][case], case
        table = named(case)
        assert after[table]["columns"] == before[table]["columns"], case
        assert after[table]["constraints"] == [[f"PK_{table}", "PK"]], case
    identity = [
        column["name"]
        for column in after[named("gain")]["columns"]
        if column["is_identity"] in (True, 1, "True")
    ]
    assert identity == ["OrderKey"]

    def swapped(case):
        return after[named(case)]["object_id"] != before[named(case)]["object_id"]

    assert after[named("gain")]["clustering"] == ["OrderDate"] and swapped("gain")
    assert before[named("change")]["clustering"] == ["OrderDate"]
    assert after[named("change")]["clustering"] == ["Region"] and swapped("change")
    assert after[named("lose")]["clustering"] == [] and swapped("lose")
    # Declared and physical agree: the table is read and not copied.
    assert after[named("same")]["clustering"] == ["OrderDate"]
    assert not swapped("same")

    # A failure after the renames leaves the table as it was, and no other.
    assert seen["rolled_back"]["status"] == "failed", seen["rolled_back"]
    assert after[named("rollback")] == before[named("rollback")]
    assert not [name for name in after if name.startswith("weaver_")], list(after)

    # A View made before the swap reads the table after it, and a later insert
    # takes a new, distinct identity value.
    assert seen["reader_rows"] == ROWS
    assert seen["identity_after_insert"]["n"] == ROWS + 1
    assert seen["identity_after_insert"]["keys"] == ROWS + 1
    assert seen["verified"]["status"] == "succeeded", seen["verified"]["error"]
