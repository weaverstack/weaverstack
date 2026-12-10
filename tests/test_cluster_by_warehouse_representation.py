"""A Warehouse table is created clustered as its document declares."""

from __future__ import annotations

from support.weaver_test import weaver_test

from weaver.build_bundle.in_place import scratch_table, warehouse_shape_check
from weaver.declaration.model import WAREHOUSE
from weaver.declaration.source import read_source_document

HEADER = (
    "Table ID: Sales.Order\nDescription: Orders.\nLineage: A file.\n"
    "Dependencies: []\nPrimary key: OrderId\n"
)
SCHEMA = (
    "Schema:\n  OrderId: int\n  OrderDate: date\n  Region: varchar(20)\n  Flag: bit\n"
)


def _source(extra="", *, schema=SCHEMA):
    return read_source_document(
        "Sales.Order.sql",
        (
            "/*\n" + HEADER + schema + extra + "*/\n"
            "select cast(1 as int) as OrderId, cast(null as date) as OrderDate,\n"
            "    cast(null as varchar(20)) as Region, cast(null as bit) as Flag\n"
        ).encode(),
        WAREHOUSE,
    )


@weaver_test()
def test_a_declared_warehouse_table_is_created_clustered():
    script = _source("Cluster by: OrderDate, Region\n").create_ddl().content
    assert ") with (cluster by ([OrderDate], [Region]));" in script
    # The key constraint follows the create, as before.
    assert script.index("with (cluster by") < script.index("add constraint [PK_Order]")


@weaver_test()
def test_an_unclustered_warehouse_table_is_created_as_before():
    script = _source("").create_ddl().content
    assert "cluster by" not in script
    assert "[Row signature] varbinary(32) not null\n);" in script


@weaver_test()
def test_an_inferred_warehouse_table_is_created_clustered():
    script = (
        _source("Cluster by: OrderDate, Row delete datetime\n", schema="")
        .create_ddl()
        .content
    )
    assert (
        "+ char(10) + N') with (cluster by ([OrderDate], [Row delete datetime]));'"
        in script
    )
    # Its query decides its columns, so the name and the type are checked there.
    assert "N'Cluster by' as metadata_kind" in script
    assert "throw 51008, @weaver_cluster_error, 1;" in script
    assert "(N'OrderDate')" in script
    # Weaver's own column is neither looked for in the query nor of a refused type.
    assert "(N'Row delete datetime')" not in script


@weaver_test()
def test_a_tracked_warehouse_table_is_created_clustered_by_its_delete_datetime():
    tracked = "Track changes: true\n"
    declared = _source(tracked).create_ddl().content
    assert ") with (cluster by ([Row delete datetime]));" in declared
    inferred = _source(tracked, schema="").create_ddl().content
    assert "+ char(10) + N') with (cluster by ([Row delete datetime]));'" in inferred
    # Weaver's own column needs no check against the query.
    assert "@weaver_cluster_error" not in inferred

    for schema in (SCHEMA, ""):
        emptied = _source(tracked + "Cluster by:\n", schema=schema)
        assert "cluster by" not in emptied.create_ddl().content
        stated = _source(tracked + "Cluster by: Region\n", schema=schema)
        assert "with (cluster by ([Region]))" in stated.create_ddl().content


@weaver_test()
def test_an_inferred_unclustered_warehouse_table_has_no_clustering_check():
    script = _source(schema="").create_ddl().content
    assert "+ char(10) + N');'" in script
    assert "@weaver_cluster_error" not in script


@weaver_test()
def test_the_shape_check_creates_its_scratch_table_from_the_same_statement():
    """A statement Fabric refuses fails the check, before any other action."""

    source = _source("Cluster by: OrderDate, Region\n")
    script = warehouse_shape_check(source)
    scratch = "[_].[" + scratch_table(source.document).removeprefix("_.") + "]"
    created = source.create_ddl().content
    statement = created[created.index("create table [Sales].[Order]") :]
    statement = statement[: statement.index(";") + 1]
    assert statement.endswith(") with (cluster by ([OrderDate], [Region]));")
    assert statement.replace("[Sales].[Order]", scratch) in script
    assert script.count(f"drop table if exists {scratch}") == 2
