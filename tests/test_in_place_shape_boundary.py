"""What the in-place shape check counts as a shape change, without a tenant.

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
    shape_differences,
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
            {"partitionColumns": ["Id"]},
            None,
            ["it is partitioned by Id, and the document partitions nothing"],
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
    ],
    ids=[
        "same",
        "alias",
        "type",
        "name",
        "added",
        "removed",
        "partitioned",
        "declared-protocol",
        "default-protocol-only",
    ],
)
def test_a_delta_shape_difference(installed, detail, declared, expected):
    assert shape_differences(WANTED, installed, detail, declared) == expected


@weaver_test()
def test_the_warehouse_check_creates_beside_compares_and_drops():
    source = read_source_document(
        "Sales.Order.sql",
        b"/*\nTable ID: Sales.Order\n\nDescription: Orders.\n\nLineage: A file.\n\n"
        b"Dependencies: []\n\nPrimary key: Id\n*/\nselect cast(1 as int) as Id\n",
        "Warehouse",
    )
    script = warehouse_shape_check(source)
    assert script.count("drop table if exists [Sales].[Order__weaver_shape]") == 2
    assert "create table [Sales].[Order__weaver_shape]" in script
    assert "object_id(N'[Sales].[Order]')" in script
    assert f"throw {SHAPE_ERROR}" in script
    assert "add it to rebuild".lower() in script.lower()
    # The installed table is never created, altered or dropped.
    assert "create table [Sales].[Order]" not in script
    assert "drop table if exists [Sales].[Order];" not in script
