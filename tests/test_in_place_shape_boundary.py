"""What the shape check of a kept Table counts as a shape change, without a tenant.

The check itself runs in Fabric (``tests/fabric/test_build_no_impact_journey``).
Here: the comparison a Delta Table's check makes over what ``DESCRIBE TABLE``
and ``DESCRIBE DETAIL`` return, and the Warehouse script's own contract.
"""

from __future__ import annotations

import pytest
from support.weaver_test import weaver_test

from weaver.build_bundle.in_place import (
    SHAPE_ERROR,
    describe_shape,
    scratch_table,
    shape_differences,
    spark_type,
    warehouse_shape_check,
)
from weaver.declaration.source import read_source_document

WANTED = [("Id", "string", True), ("Amount", "bigint", False)]
DESCRIBED = [
    {"col_name": "Id", "data_type": "string"},
    {"col_name": "Amount", "data_type": "bigint"},
    {"col_name": "", "data_type": ""},
    {"col_name": "# Partition Information", "data_type": ""},
]


@weaver_test()
def test_describe_stops_at_the_first_section():
    assert describe_shape(DESCRIBED) == [("Id", "string"), ("Amount", "bigint")]


@weaver_test()
@pytest.mark.parametrize(
    "installed, detail, declared, expected",
    [
        ([("Id", "string"), ("Amount", "bigint")], {}, None, []),
        ([("Id", "string"), ("Amount", "long")], {}, None, []),
        (
            [("Id", "string"), ("Amount", "int")],
            {},
            None,
            ["column 2 is Amount int and would be Amount bigint"],
        ),
        (
            [("Id", "string"), ("Total", "bigint")],
            {},
            None,
            ["column 2 is Total bigint and would be Amount bigint"],
        ),
        ([("Id", "string")], {}, None, ["column 2 Amount bigint would be added"]),
        (
            [("Id", "string"), ("Amount", "bigint"), ("Extra", "string")],
            {},
            None,
            ["column 3 Extra string would go"],
        ),
        (
            [("Id", "string"), ("Amount", "bigint")],
            {"minReaderVersion": 1, "minWriterVersion": 2},
            {"minReaderVersion": 3, "minWriterVersion": None},
            ["Delta minReaderVersion is 1 and would be 3"],
        ),
        (
            [("Id", "string"), ("Amount", "bigint")],
            {"minReaderVersion": 1, "minWriterVersion": 2},
            {"minReaderVersion": None, "minWriterVersion": None},
            [],
        ),
        # Delta reports a table-features protocol whose only reader feature is
        # column mapping as reader 2: what ALTER TABLE … CLUSTER BY leaves.
        (
            [("Id", "string"), ("Amount", "bigint")],
            {"minReaderVersion": 2, "minWriterVersion": 7},
            {"minReaderVersion": 3, "minWriterVersion": 7},
            [],
        ),
        (
            [("Id", "string"), ("Amount", "bigint")],
            {"minReaderVersion": 2, "minWriterVersion": 5},
            {"minReaderVersion": 3, "minWriterVersion": 7},
            [
                "Delta minReaderVersion is 2 and would be 3",
                "Delta minWriterVersion is 5 and would be 7",
            ],
        ),
        (
            [("Id", "string"), ("Amount", "bigint")],
            {"minReaderVersion": 1, "minWriterVersion": 7},
            {"minReaderVersion": 3, "minWriterVersion": 7},
            ["Delta minReaderVersion is 1 and would be 3"],
        ),
    ],
    ids=[
        "same",
        "alias",
        "type",
        "name",
        "added",
        "removed",
        "declared-protocol",
        "default-protocol-only",
        "feature-protocol-reported-as-reader-2",
        "legacy-protocol",
        "feature-protocol-without-column-mapping",
    ],
)
def test_a_delta_shape_difference(installed, detail, declared, expected):
    assert shape_differences(WANTED, installed, detail, declared) == expected


@weaver_test()
@pytest.mark.parametrize(
    "declared, described",
    [
        ("real", "float"),
        ("FLOAT", "float"),
        ("bigint", "long"),
        ("integer", "int"),
        ("smallint", "short"),
        ("tinyint", "byte"),
        ("decimal", "decimal(10,0)"),
        ("decimal(12)", "decimal(12,0)"),
        ("numeric(12, 2)", "decimal(12,2)"),
        ("dec(5,1)", "decimal(5,1)"),
        ("timestamp_ltz", "timestamp"),
        ("ARRAY< INTEGER >", "array<int>"),
        ("map<string, real>", "map<string,float>"),
        ("struct<a: bigint, b: decimal>", "struct<a:long,b:decimal(10,0)>"),
    ],
)
def test_spellings_spark_reads_as_one_type_compare_equal(declared, described):
    assert spark_type(declared) == spark_type(described)
    assert (
        shape_differences(
            [("Id", "string", True), ("Amount", declared, False)],
            [("Id", "string"), ("Amount", described)],
            {},
        )
        == []
    )


@weaver_test()
@pytest.mark.parametrize(
    "declared, described",
    [
        ("string", "varchar(10)"),
        ("varchar(10)", "varchar(20)"),
        ("string", "char(10)"),
        ("float", "double"),
        ("decimal", "decimal(12,0)"),
        ("decimal(10,2)", "decimal(10,0)"),
        ("timestamp", "timestamp_ntz"),
        ("int", "bigint"),
        ("array<int>", "array<bigint>"),
        ("struct<a:int>", "struct<b:int>"),
    ],
)
def test_genuinely_different_types_are_still_refused(declared, described):
    assert spark_type(declared) != spark_type(described)
    assert shape_differences(
        [("Id", "string", True), ("Amount", declared, False)],
        [("Id", "string"), ("Amount", described)],
        {},
    ) == [f"column 2 is Amount {described} and would be Amount {declared}"]


@weaver_test()
def test_the_warehouse_check_creates_beside_compares_and_drops():
    source = read_source_document(
        "Sales.Order.sql",
        b"/*\nTable ID: Sales.Order\n\nDescription: Orders.\n\nLineage: A file.\n\n"
        b"Dependencies:\n  - Sales.Source\n\nPrimary key: Id\n\n"
        b"Schema:\n  Id: int\n*/\nselect cast(Id as int) as Id from Sales.Source\n",
        "Warehouse",
    )
    script = warehouse_shape_check(source)
    scratch = scratch_table(source.document)
    # In Weaver's own schema, so the check drops only what it created.
    assert scratch.startswith("_.weaver_shape_")
    quoted = "[_].[" + scratch.removeprefix("_.") + "]"
    assert script.count(f"drop table if exists {quoted}") == 2
    assert f"create table {quoted}" in script
    # Only the declared columns are compared (R6): the query is never run.
    assert "[Id] int" in script
    assert "Sales.Source" not in script and "#weaver_shape" not in script
    assert "c.collation_name" in script
    assert "object_id(N'[Sales].[Order]')" in script
    assert f"throw {SHAPE_ERROR}" in script
    assert "name it in rebuild" in script
    # The installed table is never created, altered or dropped.
    assert "create table [Sales].[Order]" not in script
    assert "drop table if exists [Sales].[Order];" not in script


@weaver_test()
def test_the_scratch_table_name_stays_short_for_any_object_name():
    long = "O" * 128
    source = read_source_document(
        f"Sales.{long}.sql",
        (
            f"/*\nTable ID: Sales.{long}\n\nDescription: Long.\n\nLineage: A file.\n\n"
            "Dependencies: []\n\nPrimary key: Id\n*/\nselect cast(1 as int) as Id\n"
        ).encode(),
        "Warehouse",
    )
    scratch = scratch_table(source.document)
    assert len(scratch.split(".")[1]) <= 128 and len(scratch) < 40
    assert scratch != scratch_table(
        read_source_document(
            "Sales.Order.sql",
            b"/*\nTable ID: Sales.Order\n\nDescription: Orders.\n\nLineage: A file."
            b"\n\nDependencies: []\n\nPrimary key: Id\n*/\nselect cast(1 as int) as Id\n",
            "Warehouse",
        ).document
    )
