"""A tracked Warehouse table as Build creates it: its key and nothing else.

A tracked table holds a key's ended rows beside its current row, so its key
constraint is the declared primary key and ``[Row update datetime]``. The
columns are an untracked table's.
"""

from __future__ import annotations

import pytest
from support.weaver_test import weaver_test

from weaver.build_bundle.in_place import warehouse_cluster_swap
from weaver.declaration.model import WAREHOUSE
from weaver.declaration.source import read_source_document

HEADER = (
    "Table ID: Sales.Order\nDescription: Orders.\nLineage: A file.\n"
    "Dependencies: []\nPrimary key: OrderId, Region\n"
)
SCHEMA = "Schema:\n  OrderId: int\n  Region: varchar(20)\n  Amount: int\n"
TRACKED = "Track changes: true\n"
SHAPES = {"declared": SCHEMA, "inferred": ""}


def _source(extra="", *, schema=SCHEMA):
    return read_source_document(
        "Sales.Order.sql",
        (
            "/*\n" + HEADER + schema + extra + "*/\n"
            "select cast(1 as int) as OrderId, cast(null as varchar(20)) as Region,\n"
            "    cast(null as int) as Amount\n"
        ).encode(),
        WAREHOUSE,
    )


def _key(script: str) -> str:
    """The key columns a creation script names, in order."""

    listed = ") as pk(column_ordinal, column_name)"
    if listed not in script:
        return script.split("primary key nonclustered (", 1)[1].split(")", 1)[0]
    # An inferred table lists its key in a CTE and quotes it on the server.
    values = script.split(listed, 1)[0].rsplit("from (values", 1)[1]
    names = [
        line.split("N'", 1)[1].split("'", 1)[0]
        for line in values.splitlines()
        if "N'" in line
    ]
    return ", ".join(f"[{name}]" for name in names)


@weaver_test()
@pytest.mark.parametrize("shape", SHAPES)
def test_a_tracked_tables_key_ends_with_its_update_datetime(shape):
    script = _source(TRACKED, schema=SHAPES[shape]).create_ddl().content
    assert _key(script) == "[OrderId], [Region], [Row update datetime]"
    assert script.count("[PK_Order]") == 1


@weaver_test()
@pytest.mark.parametrize("shape", SHAPES)
def test_an_untracked_tables_key_is_its_primary_key(shape):
    for stated in ("", "Track changes: false\n"):
        script = _source(stated, schema=SHAPES[shape]).create_ddl().content
        assert _key(script) == "[OrderId], [Region]"


@weaver_test()
@pytest.mark.parametrize("shape", SHAPES)
def test_tracking_changes_only_the_key_and_the_default_clustering(shape):
    """With the default clustering emptied, the key is the one difference."""

    plain = _source(schema=SHAPES[shape]).create_ddl().content
    tracked = _source(TRACKED + "Cluster by:\n", schema=SHAPES[shape])
    script = tracked.create_ddl().content
    if shape == "declared":
        widened = "([OrderId], [Region], [Row update datetime])"
        assert script == plain.replace("([OrderId], [Region])", widened)
    else:
        added = "\n      , (3, N'Row update datetime')"
        marker = "(2, N'Region')"
        assert script == plain.replace(marker, marker + added, 1)


@weaver_test()
def test_the_cluster_swap_adds_a_tracked_tables_key_again():
    tracked = _source(TRACKED + "Cluster by: Region\n").document
    script = warehouse_cluster_swap(tracked)
    assert (
        "alter table [Sales].[Order] add constraint [PK_Order] primary key "
        "nonclustered ([OrderId], [Region], [Row update datetime]) not enforced;"
    ) in script
    assert script.index("drop table") < script.index("add constraint")
    # The default clustering is swapped in the same way.
    default = warehouse_cluster_swap(_source(TRACKED).document)
    assert "<> N'[Row delete datetime]'\nbegin" in default
    assert "with (cluster by ([Row delete datetime])) as" in default
