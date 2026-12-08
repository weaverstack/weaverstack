"""A Table's clustering is its ``Cluster by`` row in ``_.KeyDictionary``.

A document that states the header has one row, whose column set is the
declared columns or empty text for an empty header. A document with no header
has no row, which says nothing about the Table. ``_.TableDictionary`` holds
no clustering, so no installed catalogue gains a column.
"""

from __future__ import annotations

import pytest
from factories import single_document_repository
from support.weaver_test import weaver_test

from weaver.catalogue.projection import project_item_catalogue
from weaver.catalogue.render import InstallationScope, render_merge
from weaver.catalogue.state import INTRODUCED_COLUMNS, Catalogue
from weaver.catalogue.tables import (
    CATALOGUE_TABLES,
    KEY_CLUSTER,
    KEY_DICTIONARY,
    KEY_PRIMARY,
    TABLE_DICTIONARY,
)
from weaver.declaration.model import WeaverDocumentId, WeaverItemId

ITEM = WeaverItemId("Warehouse", "Reporting")

TABLE = """\
/*
Table ID: Sales.{name}
Description: Orders.
Lineage: Inline.
Dependencies: []
Primary key: OrderId
{header}*/
select cast(1 as int) as OrderId, cast(null as date) as OrderDate,
       cast(null as varchar(20)) as Region
"""

VIEW = """\
/*
View ID: Sales.Recent
Description: Recent orders.
Lineage: $Sales.Order
*/
select OrderId from Sales.[Order]
"""


@pytest.fixture
def projected(tmp_path):
    """One item's dictionary rows: a clustered Table, one whose header is
    empty, one with no header, and a View."""

    repository = single_document_repository(
        tmp_path,
        item=str(ITEM),
        schemas=("Sales",),
        documents={
            "Sales.Order.sql": TABLE.format(
                name="Order", header="Cluster by: OrderDate, Region\n"
            ),
            "Sales.Emptied.sql": TABLE.format(name="Emptied", header="Cluster by:\n"),
            "Sales.Plain.sql": TABLE.format(name="Plain", header=""),
            "Sales.Recent.sql": VIEW,
        },
    )
    model = next(model for model in repository.items if model.identity == ITEM)
    return project_item_catalogue(repository, item=ITEM, retained=model.declarations)


def identity(name) -> WeaverDocumentId:
    return WeaverDocumentId.parse(f"{ITEM}/Sales.{name}")


@weaver_test()
def test_each_table_that_states_the_header_has_one_cluster_by_row(projected):
    rows = projected.rows[KEY_DICTIONARY.name]
    clustered = [row for row in rows if row["key_type"] == KEY_CLUSTER]

    # One row per stated header; the Table with none and the View have none.
    assert {row["object_name"]: row["column_set"] for row in clustered} == {
        "Order": "OrderDate, Region",
        "Emptied": "",
    }
    assert {
        (row["item_type"], row["item_name"], row["schema_name"]) for row in clustered
    } == {("Warehouse", "Reporting", "Sales")}


@weaver_test()
def test_a_cluster_by_row_carries_its_tables_signature(projected):
    """So it is published, changed and removed with the Table's other rows."""

    def signatures(table, **where):
        return {
            row["object_name"]: row["signature"]
            for row in projected.rows[table.name]
            if all(row[name] == value for name, value in where.items())
        }

    clustered = signatures(KEY_DICTIONARY, key_type=KEY_CLUSTER)
    keys = signatures(KEY_DICTIONARY, key_type=KEY_PRIMARY)
    tables = signatures(TABLE_DICTIONARY)
    assert set(clustered) == {"Order", "Emptied"}
    for name, signature in clustered.items():
        assert signature and signature == keys[name] == tables[name]


@weaver_test()
def test_the_table_dictionary_holds_no_clustering(projected):
    assert "cluster_by" not in {column.name for column in TABLE_DICTIONARY.columns}
    assert all("cluster_by" not in row for row in projected.rows[TABLE_DICTIONARY.name])
    # The rows are in a table every catalogue has, so no catalogue is upgraded.
    assert all("Cluster by" not in added for added in INTRODUCED_COLUMNS.values())
    assert KEY_DICTIONARY.name not in INTRODUCED_COLUMNS
    for table in CATALOGUE_TABLES:
        assert "Cluster by" not in {
            table.public_name_of(column.name) for column in table.columns
        }, table.name


@weaver_test()
def test_the_catalogue_reads_no_row_an_empty_row_and_a_column_set_apart(projected):
    catalogue = Catalogue({ITEM: projected.rows})

    assert catalogue.clustering(identity("Order")) == ("OrderDate", "Region")
    # A row that says the Table is not clustered, against no row at all.
    assert catalogue.clustering(identity("Emptied")) == ()
    assert catalogue.clustering(identity("Plain")) is None
    assert catalogue.clustering(identity("Recent")) is None
    assert catalogue.clustering(identity("Absent")) is None


@weaver_test()
def test_a_lakehouse_tables_row_is_found_by_its_area_and_schema():
    item = WeaverItemId("Lakehouse", "Sales")
    row = {
        "item_type": "Lakehouse",
        "item_name": "Sales",
        "schema_name": "Tables/Sales",
        "object_name": "Order",
        "key_type": KEY_CLUSTER,
        "column_set": "Order Date, Region",
        "signature": "s",
    }
    key = {**row, "key_type": KEY_PRIMARY, "column_set": "Id"}
    catalogue = Catalogue({item: {KEY_DICTIONARY.name: (key, row)}})

    found = catalogue.clustering(
        WeaverDocumentId.parse("Lakehouse/Sales/Tables/Sales.Order")
    )
    # Names are split on the separator, so one holding a space stays whole.
    assert found == ("Order Date", "Region")
    assert (
        catalogue.clustering(
            WeaverDocumentId.parse("Lakehouse/Sales/Tables/Sales.Other")
        )
        is None
    )


@weaver_test()
def test_an_empty_column_set_is_published_as_empty_text(projected):
    """``Column set`` is not nullable: an empty header is ``N''``, never NULL."""

    rows = [
        row
        for row in projected.rows[KEY_DICTIONARY.name]
        if row["key_type"] == KEY_CLUSTER
    ]
    statement = render_merge(
        KEY_DICTIONARY, rows, scope=InstallationScope("Warehouse", "Reporting")
    )
    assert (
        "(N'Warehouse', N'Reporting', N'Sales', N'Emptied', N'Cluster by', N'', N'"
        in (statement)
    )
    assert (
        "(N'Warehouse', N'Reporting', N'Sales', N'Order', N'Cluster by', "
        "N'OrderDate, Region', N'"
    ) in statement
    values = statement.split("FROM (VALUES", 1)[1].split(") AS source_values", 1)[0]
    assert "NULL" not in values
