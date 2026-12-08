"""A Lakehouse Table is clustered once either route has created it."""

from __future__ import annotations

import hashlib
import json

import pytest
from support.weaver_test import weaver_test

from weaver.build_bundle.executors.base import InstallationContext, ResolvedTarget
from weaver.build_bundle.executors.spark_table import SparkTableExecutor
from weaver.build_bundle.models import BoundTarget, InstallAction
from weaver.declaration.clustering import (
    DELTA_STATS_PROPERTY,
    delta_cluster_statements,
    delta_clustering,
    delta_stats_columns,
)
from weaver.declaration.model import LAKEHOUSE
from weaver.declaration.source import read_source_document
from weaver.errors import BuildError, InstallError
from weaver.spark import FabricSparkTarget
from weaver.store import FilesystemStore
from weaver.targets import ItemRef

HEADER = (
    "Table ID: Sales.Order\nDescription: Orders.\nLineage: A file.\n"
    "Dependencies: []\nPrimary key: OrderId\n"
)
SCHEMA = (
    "Schema:\n  OrderId: bigint\n  OrderDate: date\n  Region: string\n  Flag: boolean\n"
)


def _source(extra="", *, schema=SCHEMA):
    return read_source_document(
        "Sales.Order.sql",
        (
            "/*\n" + HEADER + schema + extra + "*/\n"
            "SELECT CAST(1 AS BIGINT) AS OrderId, CAST(NULL AS DATE) AS OrderDate,\n"
            "    CAST(NULL AS STRING) AS Region, CAST(NULL AS BOOLEAN) AS Flag;\n"
        ).encode(),
        LAKEHOUSE,
    )


def _context(statements, *, direct, created):
    destination = FabricSparkTarget("Demo", "Sales")

    def sql(batch, **_options):
        statements.extend(batch)
        return [
            {"col_name": "OrderId", "data_type": "bigint"},
            {"col_name": "OrderDate", "data_type": "date"},
            {"col_name": "Region", "data_type": "string"},
            {"col_name": "Flag", "data_type": "boolean"},
        ]

    def create(qualified, _columns, **_options):
        # Clustering follows creation, whichever route created the Table.
        assert not [s for s in statements if "CLUSTER BY" in s]
        created.append(qualified)

    return InstallationContext(
        resolver=None,
        store=FilesystemStore(),
        target=ResolvedTarget(
            bound=BoundTarget(id="lakehouse-Sales", kind="lakehouse", item_id="Sales"),
            lakehouse=ItemRef("Sales"),
            destination=destination,
        ),
        spark_sql_batch=sql,
        create_delta_table=create,
        create_direct_delta_table=create if direct else None,
    )


def _create(source, context):
    payload = source.create_ddl(destination=FabricSparkTarget("Demo", "Sales")).content
    action = InstallAction(
        id="create",
        kind="build_table",
        executor="spark_table",
        resource_node_id=None,
        payload="payload/create.json",
        payload_sha256=hashlib.sha256(payload.encode()).hexdigest(),
    )
    return SparkTableExecutor().execute(action, payload.encode(), context)


@weaver_test()
def test_the_creation_payload_carries_the_physical_clustering_columns():
    source = _source("Cluster by: OrderDate, Row delete datetime\n")
    payload = json.loads(
        source.create_ddl(destination=FabricSparkTarget("Demo", "Sales")).content
    )
    assert payload["cluster_by"] == ["OrderDate", "row_delete_datetime"]
    assert ["Cluster by", "OrderDate"] in payload["references"]


@weaver_test()
@pytest.mark.parametrize(
    "stated, clustered",
    [
        ("", ["row_delete_datetime"]),
        ("Cluster by:\n", []),
        ("Cluster by: Region\n", ["Region"]),
    ],
)
def test_a_tracked_tables_payload_is_clustered_by_its_delete_datetime_by_default(
    stated, clustered
):
    source = _source("Track changes: true\n" + stated)
    payload = json.loads(
        source.create_ddl(destination=FabricSparkTarget("Demo", "Sales")).content
    )
    assert payload["cluster_by"] == clustered


@weaver_test()
@pytest.mark.parametrize("direct", [False, True])
def test_a_lakehouse_table_is_clustered_once_either_route_has_created_it(direct):
    statements, created = [], []
    details = _create(
        _source("Cluster by: OrderDate, Region\n"),
        _context(statements, direct=direct, created=created),
    )
    table = "`Demo`.`Sales`.`Sales`.`Order`"
    assert created == [table]
    assert statements[-1] == f"ALTER TABLE {table} CLUSTER BY (`OrderDate`, `Region`)"
    assert details["cluster_by"] == ["OrderDate", "Region"]


@weaver_test()
@pytest.mark.parametrize("direct", [False, True])
def test_an_unclustered_lakehouse_table_is_created_as_before(direct):
    statements, created = [], []
    _create(_source(), _context(statements, direct=direct, created=created))
    assert len(created) == 1
    assert not [s for s in statements if "CLUSTER" in s or "TBLPROPERTIES" in s]


@weaver_test()
def test_an_inferred_column_delta_cannot_cluster_is_refused_before_creation():
    statements, created = [], []
    source = _source("Cluster by: Flag\n", schema="")
    with pytest.raises(InstallError) as refused:
        _create(source, _context(statements, direct=True, created=created))
    assert "a Lakehouse cannot cluster by its type, boolean" in str(refused.value)
    assert created == []


@weaver_test()
def test_an_inferred_column_the_query_does_not_return_is_refused():
    statements, created = [], []
    source = _source("Cluster by: Missing\n", schema="")
    with pytest.raises(BuildError, match="Cluster by"):
        _create(source, _context(statements, direct=True, created=created))
    assert created == []


# --- Delta statistics and the statements --------------------------------------------


def _wide(count=40):
    types = {3: "boolean", 4: "array<int>", 5: "binary"}
    return [(f"Col {n}", types.get(n, "int")) for n in range(1, count + 1)]


@weaver_test()
def test_a_leading_clustering_column_needs_no_statistics_property():
    assert delta_stats_columns(_wide(), ["Col 32", "Col 1"]) is None
    assert delta_cluster_statements("t", ["Col 32"], _wide()) == [
        "ALTER TABLE t CLUSTER BY (`Col 32`)"
    ]


@weaver_test()
def test_a_clustering_column_beyond_the_first_32_is_named_for_statistics():
    """With the leading columns Delta would have gathered statistics for."""

    stats = delta_stats_columns(_wide(), ["Col 2", "Col 40"])
    leading = [f"Col {n}" for n in range(1, 33) if n not in (3, 4, 5)]
    assert stats == (*leading, "Col 40")
    statements = delta_cluster_statements("t", ["Col 2", "Col 40"], _wide())
    listed = ",".join(f"`{name}`" for name in stats)
    assert statements == [
        f"ALTER TABLE t SET TBLPROPERTIES ('{DELTA_STATS_PROPERTY}' = '{listed}')",
        "ALTER TABLE t CLUSTER BY (`Col 2`, `Col 40`)",
    ]


@weaver_test()
def test_the_statistics_property_changes_only_under_an_unclustered_table():
    statements = delta_cluster_statements("t", ["Col 40"], _wide(), clustered=True)
    assert statements[0] == "ALTER TABLE t CLUSTER BY NONE"
    assert DELTA_STATS_PROPERTY in statements[1]
    assert statements[2] == "ALTER TABLE t CLUSTER BY (`Col 40`)"


@weaver_test()
def test_no_columns_remove_the_clustering():
    assert delta_cluster_statements("t", [], _wide()) == [
        "ALTER TABLE t CLUSTER BY NONE"
    ]


@weaver_test()
@pytest.mark.parametrize(
    "detail, expected",
    [
        ({}, ()),
        ({"clusteringColumns": []}, ()),
        ({"clusteringColumns": ["`Order Date`", "Region"]}, ("Order Date", "Region")),
        ({"clusteringColumns": ["`a``b`"]}, ("a`b",)),
        ({"clusteringColumns": '["Region"]'}, ("Region",)),
    ],
)
def test_delta_reports_its_clustering_columns_quoted_where_needed(detail, expected):
    assert delta_clustering(detail) == expected
