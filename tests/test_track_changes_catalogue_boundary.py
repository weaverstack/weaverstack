"""``_.TableDictionary`` records which Tables track changes.

The column is nullable and newer than the catalogues already installed, so a
Build adds it in place and every row it holds stays. It records true for a
tracked Table and is null for everything else.

``_.KeyDictionary`` holds what a tracked Table is built with, which is what
its load repairs it to: its key with the update datetime, and its default
clustering on the delete datetime.
"""

from __future__ import annotations

from factories import single_document_repository
from support.weaver_test import weaver_test

from weaver.catalogue.projection import project_item_catalogue
from weaver.catalogue.tables import (
    BOOLEAN,
    KEY_CLUSTER,
    KEY_DICTIONARY,
    KEY_PRIMARY,
    TABLE_DICTIONARY,
)
from weaver.declaration.model import LAKEHOUSE, WAREHOUSE, WeaverItemId
from weaver.declaration.source import read_source_document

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


def _projected(tmp_path):
    repository = single_document_repository(
        tmp_path,
        item=str(ITEM),
        schemas=("Sales",),
        documents={
            "Sales.Order.sql": TABLE.format(
                name="Order", header="Track changes: true\n"
            ),
            "Sales.Stated.sql": TABLE.format(
                name="Stated", header="Track changes: false\n"
            ),
            "Sales.Plain.sql": TABLE.format(name="Plain", header=""),
            "Sales.Recent.sql": VIEW,
        },
    )
    model = next(model for model in repository.items if model.identity == ITEM)
    return project_item_catalogue(
        repository, item=ITEM, retained=model.declarations
    ).rows


def _dictionary(tmp_path):
    rows = _projected(tmp_path)[TABLE_DICTIONARY.name]
    return {row["object_name"]: row for row in rows}


def _keys(tmp_path, key_type):
    return {
        row["object_name"]: row["column_set"]
        for row in _projected(tmp_path)[KEY_DICTIONARY.name]
        if row["key_type"] == key_type
    }


@weaver_test()
def test_the_dictionary_records_true_for_a_tracked_table_and_null_otherwise(tmp_path):
    rows = _dictionary(tmp_path)
    assert {name: row["track_changes"] for name, row in rows.items()} == {
        "Order": True,
        "Stated": None,
        "Plain": None,
        "Recent": None,
    }


@weaver_test()
def test_a_tracked_tables_key_row_carries_its_update_datetime(tmp_path):
    """The row is what a load repairs a Warehouse table's constraint to."""

    assert _keys(tmp_path, KEY_PRIMARY) == {
        "Order": "OrderId, Row update datetime",
        "Stated": "OrderId",
        "Plain": "OrderId",
    }
    # The declared key stays where the kept Table's shape check reads it.
    assert _dictionary(tmp_path)["Order"]["primary_key"] == "OrderId"


@weaver_test()
def test_a_tracked_tables_default_clustering_is_its_cluster_by_row(tmp_path):
    """An untracked Table with no header has no row: nothing is said of it."""

    assert _keys(tmp_path, KEY_CLUSTER) == {"Order": "Row delete datetime"}


@weaver_test()
def test_each_engine_names_a_tracked_tables_columns_as_it_stores_them():
    lake = read_source_document(
        "Sales.Order.sql",
        b"/*\nTable ID: Sales.Order\nDescription: Orders.\nLineage: Inline.\n"
        b"Dependencies: []\nPrimary key: OrderId\nTrack changes: true\n"
        b"Schema:\n  OrderId: bigint\n*/\nselect 1 as OrderId;\n",
        LAKEHOUSE,
    ).document
    house = read_source_document(
        "Sales.Order.sql",
        TABLE.format(name="Order", header="Track changes: true\n").encode(),
        WAREHOUSE,
    ).document

    assert lake.key_columns == ("OrderId", "row_update_datetime")
    assert lake.cluster_by == ("row_delete_datetime",)
    assert house.key_columns == ("OrderId", "Row update datetime")
    assert house.cluster_by == ("Row delete datetime",)
    assert lake.records_cluster_by and house.records_cluster_by


@weaver_test()
def test_the_column_is_a_nullable_flag():
    column = TABLE_DICTIONARY.column("track_changes")
    assert column.type == BOOLEAN and not column.not_null
    assert TABLE_DICTIONARY.public_name_of("track_changes") == "Track changes"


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
            if column.name != "track_changes"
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
        "track-changes-upgrade",
    )
    upgrade = next(
        action
        for _, _, action in bundle.plan.actions()
        if action.id == "upgrade-catalogue"
    )
    sql = bundle.store.read(bundle.location / upgrade.payload).decode()

    assert set(catalogue.schema_additions) == {("TableDictionary", "Track changes")}
    assert "ALTER TABLE [_].[TableDictionary] ADD [Track changes] bit NULL;" in sql
    assert "DROP " not in sql
    assert "DELETE FROM" not in sql
