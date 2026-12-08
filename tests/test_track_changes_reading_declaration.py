"""``dataframe(is_current=True)``: the current rows of a table, read by a load.

A tracked Table keeps the rows its loads replaced and removed, ended. A raw
read returns every row; ``is_current`` leaves the ended ones out, on
``Table.dataframe`` and on a table shortcut's reader, which is how a consumer
in another item reaches the table. The fakes record what a frame was asked
for and evaluate nothing: what the predicate returns is Fabric's to answer
(``tests/fabric/test_track_changes_journey.py``).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from support.weaver_test import weaver_test

from weaver import Table
from weaver.declaration.metadata import PYTHON, parse_document
from weaver.lakehouse import Lakehouse
from weaver.shortcuts import SchemaShortcut, TableShortcut
from weaver.spark import FabricSparkTarget

BUSINESS = ("order_id", "amount")
DELTA = (
    *BUSINESS,
    "row_insert_datetime",
    "row_update_datetime",
    "row_delete_datetime",
    "row_signature",
)
#: The same table as a Warehouse stores it, reached through a shortcut.
WAREHOUSE = (
    *BUSINESS,
    "Row insert datetime",
    "Row update datetime",
    "Row delete datetime",
    "Row signature",
)
LIVE = "CAST('9999-12-31 23:59:59.999999' AS TIMESTAMP)"

LAKEHOUSE = Lakehouse(
    name="Sales_LH",
    spark_root="abfss://ws@onelake.dfs.fabric.microsoft.com/lh",
    destination=FabricSparkTarget(workspace="Weaver", lakehouse="Sales_LH"),
)


@dataclass
class _Frame:
    columns: tuple = DELTA
    filters: tuple = ()
    limited: int | None = None

    def where(self, predicate: str) -> "_Frame":
        return _Frame(self.columns, (*self.filters, predicate), self.limited)

    def select(self, *names: str) -> "_Frame":
        return _Frame(tuple(names), self.filters, self.limited)

    def limit(self, count: int) -> "_Frame":
        return _Frame(self.columns, self.filters, count)


@dataclass
class _Spark:
    stored: tuple = DELTA
    loaded: list = field(default_factory=list)

    @property
    def read(self):
        return self

    def format(self, _name):
        return self

    def load(self, path) -> _Frame:
        self.loaded.append(str(path))
        return _Frame(self.stored)


def _order(spark, *, tracked: bool):
    header = (
        "Table ID: Sales.Order\n\nDescription: Orders.\n\nLineage: A file.\n\n"
        "Primary key: order_id\n\n"
        + ("Track changes: true\n\n" if tracked else "")
        + "Schema:\n  order_id: string\n  amount: int\n"
    )

    class Sales__Order(Table):
        def _document(self):
            return parse_document(header, language=PYTHON)

        def read(self):
            return [], []

    return Sales__Order(spark, lakehouse=LAKEHOUSE)


# --- Table.dataframe ---------------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("tracked", [True, False])
def test_a_raw_read_returns_every_row(tracked):
    frame = _order(_Spark(), tracked=tracked).dataframe()
    assert frame.filters == ()
    assert frame.columns == ("`order_id`", "`amount`")


@weaver_test()
@pytest.mark.parametrize("tracked", [True, False])
def test_is_current_keeps_the_rows_with_the_live_delete_datetime(tracked):
    """One predicate, whatever the table declares: an untracked table holds no
    other row, so it returns them all."""

    frame = _order(_Spark(), tracked=tracked).dataframe(is_current=True)
    assert frame.filters == (f"`row_delete_datetime` = {LIVE}",)
    # Filtered on a column the projection then leaves out.
    assert frame.columns == ("`order_id`", "`amount`")


@weaver_test()
def test_is_current_and_the_audit_columns_are_independent():
    frame = _order(_Spark(), tracked=True).dataframe(
        row_audit_columns=True, is_current=True
    )
    assert frame.filters == (f"`row_delete_datetime` = {LIVE}",)
    assert frame.columns[-3:] == (
        "`row_insert_datetime`",
        "`row_update_datetime`",
        "`row_delete_datetime`",
    )


@weaver_test()
def test_an_empty_dataframe_is_unfiltered():
    empty = _order(_Spark(), tracked=True).empty_dataframe()
    assert empty.filters == () and empty.limited == 0


# --- the shortcut reader -------------------------------------------------------------


def _shortcut(spark):
    return TableShortcut(schema="Sales", object="Order")(_order(spark, tracked=False))


@weaver_test()
def test_a_shortcut_read_returns_every_row_and_every_column():
    frame = _shortcut(_Spark()).dataframe()
    assert frame.filters == () and frame.columns == DELTA


@weaver_test()
@pytest.mark.parametrize(
    "stored, column",
    [(DELTA, "row_delete_datetime"), (WAREHOUSE, "Row delete datetime")],
)
def test_a_shortcut_reader_filters_on_the_delete_datetime_as_it_is_stored(
    stored, column
):
    spark = _Spark(stored)
    frame = _shortcut(spark).dataframe(is_current=True)
    assert frame.filters == (f"`{column}` = {LIVE}",)
    assert frame.columns == stored
    assert spark.loaded == [
        "abfss://ws@onelake.dfs.fabric.microsoft.com/lh/Tables/Sales/Order"
    ]


@weaver_test()
def test_a_table_weaver_does_not_load_is_returned_whole():
    """A physical shortcut may reach a table with no delete datetime at all."""

    frame = _shortcut(_Spark(BUSINESS)).dataframe(is_current=True)
    assert frame.filters == () and frame.columns == BUSINESS


@weaver_test()
def test_a_schema_shortcuts_tables_take_is_current_too():
    owner = _order(_Spark(), tracked=False)
    frame = SchemaShortcut(schema="Sales")(owner).Order.dataframe(is_current=True)
    assert frame.filters == (f"`row_delete_datetime` = {LIVE}",)
