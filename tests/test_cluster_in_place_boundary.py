"""Deploying a Table's declared clustering with its data kept, without a tenant.

The comparison with the physical table runs in Fabric
(``tests/fabric/test_cluster_by_boundary``). Here: what each engine's action
reads, and what it does about a difference.
"""

from __future__ import annotations

import hashlib

import pytest
from support.weaver_test import weaver_test

from weaver.build_bundle.executors.base import InstallationContext, ResolvedTarget
from weaver.build_bundle.executors.spark_table import (
    SparkTableExecutor,
    deploy_delta_clustering,
)
from weaver.build_bundle.in_place import (
    CLUSTER_TABLE,
    swap_tables,
    warehouse_cluster_swap,
)
from weaver.build_bundle.models import BoundTarget, InstallAction
from weaver.declaration.model import LAKEHOUSE, WAREHOUSE
from weaver.declaration.source import read_source_document
from weaver.errors import InstallError
from weaver.spark import FabricSparkTarget
from weaver.store import FilesystemStore
from weaver.targets import ItemRef

TABLE = "`Demo`.`Sales`.`Sales`.`Order`"
DESCRIBED = [
    {"col_name": "OrderId", "data_type": "bigint"},
    {"col_name": "Order Date", "data_type": "date"},
    {"col_name": "Region", "data_type": "string"},
    {"col_name": "Flag", "data_type": "boolean"},
    {"col_name": "", "data_type": ""},
    {"col_name": "# Clustering Information", "data_type": ""},
    {"col_name": "# col_name", "data_type": "data_type"},
    {"col_name": "Region", "data_type": "string"},
]


def _spark(clustered):
    """A ``run`` that answers as a Table clustered by ``clustered`` would."""

    statements = []

    def run(statement):
        statements.append(statement)
        if statement.startswith("DESCRIBE DETAIL"):
            return [{"clusteringColumns": list(clustered), "minReaderVersion": 2}]
        if statement.startswith("DESCRIBE TABLE"):
            return DESCRIBED
        return []

    return run, statements


# --- Lakehouse ----------------------------------------------------------------------


@weaver_test()
def test_a_table_clustered_as_declared_costs_one_read_and_no_write():
    # Delta quotes a name that needs it; the document does not.
    run, statements = _spark(["`Order Date`", "Region"])
    result = deploy_delta_clustering(
        run, TABLE, ["Order Date", "Region"], optimise=True
    )
    assert statements == [f"DESCRIBE DETAIL {TABLE}"]
    assert result == {
        "cluster_by": ["Order Date", "Region"],
        "clustering_changed": False,
    }


@weaver_test()
def test_an_unclustered_table_is_clustered_then_optimised_once():
    run, statements = _spark([])
    result = deploy_delta_clustering(run, TABLE, ["Order Date"], optimise=True)
    assert statements == [
        f"DESCRIBE DETAIL {TABLE}",
        f"DESCRIBE TABLE {TABLE}",
        f"ALTER TABLE {TABLE} CLUSTER BY (`Order Date`)",
        f"OPTIMIZE {TABLE}",
    ]
    assert result["clustering_changed"] is True
    assert result["clustered_before"] == [] and result["optimised"] == "OPTIMIZE"


@weaver_test()
@pytest.mark.parametrize(
    "clustered, declared",
    [(["Region"], ["Order Date"]), (["Region", "OrderId"], ["OrderId", "Region"])],
    ids=["other columns", "another order"],
)
def test_a_table_clustered_otherwise_is_optimised_in_full(clustered, declared):
    run, statements = _spark(clustered)
    result = deploy_delta_clustering(run, TABLE, declared, optimise=True)
    assert statements[2].startswith(f"ALTER TABLE {TABLE} CLUSTER BY (")
    assert statements[3:] == [f"OPTIMIZE {TABLE} FULL"]
    assert result["clustered_before"] == clustered
    assert result["optimised"] == "OPTIMIZE FULL"


@weaver_test()
def test_removing_clustering_rewrites_nothing():
    run, statements = _spark(["Region"])
    result = deploy_delta_clustering(run, TABLE, [], optimise=True)
    assert statements == [
        f"DESCRIBE DETAIL {TABLE}",
        f"ALTER TABLE {TABLE} CLUSTER BY NONE",
    ]
    assert result["cluster_by"] == [] and result["optimised"] is None


@weaver_test()
def test_an_empty_table_is_clustered_without_an_optimise():
    run, statements = _spark([])
    deploy_delta_clustering(run, TABLE, ["Region"], optimise=False)
    assert statements[-1] == f"ALTER TABLE {TABLE} CLUSTER BY (`Region`)"


@weaver_test()
@pytest.mark.parametrize(
    "declared, message",
    [
        (["Missing"], "names column(s) the table does not have: Missing"),
        (["Flag"], "a Lakehouse cannot cluster by its type, boolean"),
    ],
)
def test_a_column_the_table_cannot_be_clustered_by_is_refused_unaltered(
    declared, message
):
    run, statements = _spark([])
    with pytest.raises(InstallError) as refused:
        deploy_delta_clustering(run, TABLE, declared, optimise=True)
    assert message in str(refused.value)
    assert not [s for s in statements if s.startswith(("ALTER", "OPTIMIZE"))]


@weaver_test()
def test_the_action_names_its_table_and_clustering_and_creates_nothing():
    source = read_source_document(
        "Sales.Order.sql",
        b"/*\nTable ID: Sales.Order\nDescription: Orders.\nLineage: A file.\n"
        b"Dependencies: []\nCluster by: [Region, Row delete datetime]\n"
        b"Schema:\n  OrderId: bigint\n  Region: string\n*/\n"
        b"SELECT CAST(1 AS BIGINT) AS OrderId, CAST(NULL AS STRING) AS Region;\n",
        LAKEHOUSE,
    )
    destination = FabricSparkTarget("Demo", "Sales")
    payload = source.create_ddl(destination=destination).content.encode()
    batches = []

    def sql(batch, **options):
        batches.append((batch, options))
        if batch[0].startswith("DESCRIBE DETAIL"):
            return [{"clusteringColumns": ["Region", "row_delete_datetime"]}]
        raise AssertionError(batch)

    def create(*_args, **_options):
        raise AssertionError("a Table that keeps its data is not created")

    context = InstallationContext(
        resolver=None,
        store=FilesystemStore(),
        target=ResolvedTarget(
            bound=BoundTarget(id="lakehouse-Sales", kind="lakehouse", item_id="Sales"),
            lakehouse=ItemRef("Sales"),
            destination=destination,
        ),
        spark_sql_batch=sql,
        create_delta_table=create,
        create_direct_delta_table=create,
    )
    action = InstallAction(
        id="cluster",
        kind=CLUSTER_TABLE,
        executor="spark_table",
        resource_node_id=None,
        payload="payload/cluster.json",
        payload_sha256=hashlib.sha256(payload).hexdigest(),
    )
    details = SparkTableExecutor().execute(action, payload, context)
    assert batches == [([f"DESCRIBE DETAIL {TABLE}"], {"exact_case": True})]
    assert details == {
        "object": TABLE,
        "cluster_by": ["Region", "row_delete_datetime"],
        "clustering_changed": False,
    }


# --- Warehouse ----------------------------------------------------------------------


def _warehouse(header, *, name="Order", key="Primary key: OrderId\n"):
    return read_source_document(
        f"Sales.{name}.sql",
        (
            f"/*\nTable ID: Sales.{name}\nDescription: Orders.\nLineage: A file.\n"
            f"Dependencies: []\n{key}{header}"
            "Schema:\n  OrderId: int\n  Order Date: date\n*/\n"
            "select cast(1 as int) as OrderId, cast(null as date) as [Order Date]\n"
        ).encode(),
        WAREHOUSE,
    ).document


@weaver_test()
def test_the_warehouse_script_reads_the_clustering_and_swaps_on_a_difference():
    document = _warehouse("Cluster by: [Order Date, OrderId]\n")
    script = warehouse_cluster_swap(document)
    copy, replaced = swap_tables(document)
    # The comparison is the table's own, in clustering order.
    assert "from sys.index_columns as ic" in script
    assert "ic.[object_id] = object_id(N'[Sales].[Order]')" in script
    assert "order by ic.data_clustering_ordinal" in script
    # No collation is named: the Warehouse's own decides whether names match.
    assert "<> N'[Order Date], [OrderId]'\nbegin" in script
    assert "collate" not in script
    # One transaction: copy, rename away, rename in, drop, add the key again.
    steps = [
        "begin transaction;",
        f"create table [Sales].[{copy}] with (cluster by ([Order Date], [OrderId])) as",
        "select * from [Sales].[Order];",
        f"exec sp_rename N'[Sales].[Order]', N'{replaced}';",
        f"exec sp_rename N'[Sales].[{copy}]', N'Order';",
        f"drop table [Sales].[{replaced}];",
        "alter table [Sales].[Order] add constraint [PK_Order] "
        "primary key nonclustered ([OrderId]) not enforced;",
        "commit transaction;",
        "if @@trancount > 0 rollback transaction;",
        "throw;",
    ]
    positions = [script.index(step) for step in steps]
    assert positions == sorted(positions)
    # Nothing is written outside the comparison's branch.
    assert script.index("begin\n    begin try") < positions[0]


@weaver_test()
@pytest.mark.parametrize("header", ["", "Cluster by: []\n"])
def test_removing_warehouse_clustering_is_the_same_copy_without_a_clause(header):
    document = _warehouse(header)
    script = warehouse_cluster_swap(document)
    copy, _replaced = swap_tables(document)
    assert "<> N''\nbegin" in script
    assert f"create table [Sales].[{copy}] as\n" in script
    assert "cluster by (" not in script


@weaver_test()
def test_a_table_with_no_key_has_no_constraint_to_add_again():
    script = warehouse_cluster_swap(_warehouse("Cluster by: [OrderId]\n", key=""))
    assert "add constraint" not in script
    assert "drop table" in script and "commit transaction;" in script


@weaver_test()
def test_the_swap_names_stay_short_and_apart_for_any_object_name():
    long = _warehouse("", name="O" * 128)
    short = _warehouse("")
    assert all(len(name) < 40 for name in swap_tables(long))
    assert len({*swap_tables(long), *swap_tables(short)}) == 4
    quoted = warehouse_cluster_swap(_warehouse("", name="O'Brien"))
    assert "object_id(N'[Sales].[O''Brien]')" in quoted
    assert "N'O''Brien';" in quoted
