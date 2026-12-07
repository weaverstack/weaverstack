"""``_.TableDictionary`` records what a Table is clustered by.

The column is nullable and newer than the catalogues already installed, so a
Build adds it in place and every row it holds stays.
"""

from __future__ import annotations

from factories import single_document_repository
from support.weaver_test import weaver_test

from weaver.catalogue.projection import project_item_catalogue
from weaver.catalogue.tables import TABLE_DICTIONARY
from weaver.declaration.model import WeaverItemId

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


@weaver_test()
def test_the_dictionary_records_each_tables_clustering(tmp_path):
    repository = single_document_repository(
        tmp_path,
        item=str(ITEM),
        schemas=("Sales",),
        documents={
            "Sales.Order.sql": TABLE.format(
                name="Order", header="Cluster by: OrderDate, Region\n"
            ),
            "Sales.Plain.sql": TABLE.format(name="Plain", header=""),
            "Sales.Recent.sql": VIEW,
        },
    )
    model = next(model for model in repository.items if model.identity == ITEM)
    rows = project_item_catalogue(
        repository, item=ITEM, retained=model.declarations
    ).rows[TABLE_DICTIONARY.name]

    assert {row["object_name"]: row["cluster_by"] for row in rows} == {
        "Order": "OrderDate, Region",
        "Plain": None,
        "Recent": None,
    }


@weaver_test()
def test_an_older_catalogue_gains_the_column_in_place(tmp_path):
    from test_semantic_model_build_cycle import bundle_for, prepared
    from test_semantic_model_catalogue_cycle import ITEM as MODEL

    from weaver.build_bundle.workflow import BuildState
    from weaver.catalogue.connection import catalogue_connection
    from weaver.catalogue.state import (
        CHECKED_TABLES,
        Catalogue,
        read_catalogue_state,
    )

    _, repository, bindings, session, state = prepared(tmp_path)
    session.answer_tsql(
        "SELECT TABLE_NAME, COLUMN_NAME, IS_NULLABLE FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = N'_'",
        [
            {
                "TABLE_NAME": table.name,
                "COLUMN_NAME": table.public_name_of(column.name),
                "IS_NULLABLE": "NO" if column.not_null else "YES",
            }
            for table in CHECKED_TABLES
            for column in table.columns
            if column.name != "cluster_by"
        ],
    )

    catalogue = Catalogue.from_mapping(
        read_catalogue_state(catalogue_connection(session), (MODEL,)).to_mapping()
    )
    bundle = bundle_for(
        tmp_path,
        repository,
        bindings,
        BuildState(catalogue, state.target_inventories),
        "cluster-by-upgrade",
    )
    upgrade = next(
        action
        for _, _, action in bundle.plan.actions()
        if action.id == "upgrade-catalogue"
    )
    sql = bundle.store.read(bundle.location / upgrade.payload).decode()

    assert set(catalogue.schema_additions) == {("TableDictionary", "Cluster by")}
    assert (
        "ALTER TABLE [_].[TableDictionary] ADD [Cluster by] varchar(1000) NULL;" in sql
    )
    assert "DROP " not in sql
    assert "DELETE FROM" not in sql
