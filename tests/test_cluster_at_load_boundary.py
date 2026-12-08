"""A load makes its Table's clustering match ``_.KeyDictionary``, without a tenant.

What Fabric does with each statement is proved there
(``tests/fabric/test_cluster_by_boundary``). Here: what a Lakehouse load reads
and runs, what the Warehouse procedure is written to do, and what a run says
about a repair.
"""

from __future__ import annotations

from dataclasses import replace
from types import MappingProxyType, SimpleNamespace

import pytest
from support.catalogues import Recording, identity, never
from support.weaver_test import weaver_test
from support.workspaces import mounted_lakehouse

from weaver import Table
from weaver.catalogue.state import Catalogue
from weaver.catalogue.tables import KEY_CLUSTER, KEY_PRIMARY
from weaver.fragments import standard_fragment
from weaver.run.outcome import settle
from weaver.run.resolution import WAREHOUSE_PROCEDURE
from weaver.run.result import LOAD_REPAIR_FAILED, LOAD_REPAIRED, rows_moved
from weaver.runtime.clustering import reconcile_clustering
from weaver.runtime.load_result import LoadResult
from weaver.spark import FabricSparkTarget

TABLE = "`Demo`.`Sales`.`Sales`.`Order`"


class _Row(dict):
    def asDict(self):
        return dict(self)


ORDER_COLUMNS = {
    "OrderId": "bigint",
    "Order Date": "date",
    "Region": "string",
    "Flag": "boolean",
}


class _Spark:
    """A session that answers as a Table clustered by ``clustered`` would."""

    def __init__(self, clustered, *, failing=None, columns=None) -> None:
        self.statements: list[str] = []
        self._clustered = list(clustered)
        self._failing = failing
        self._columns = columns or ORDER_COLUMNS

    def sql(self, statement):
        self.statements.append(statement)
        if self._failing and statement.startswith(self._failing):
            raise RuntimeError("the engine refused it")
        rows = (
            [_Row(clusteringColumns=self._clustered)]
            if statement.startswith("DESCRIBE DETAIL")
            else []
        )
        return SimpleNamespace(collect=lambda: rows)

    def table(self, _name):
        return SimpleNamespace(
            schema=SimpleNamespace(
                fields=[
                    SimpleNamespace(
                        name=name,
                        dataType=SimpleNamespace(
                            simpleString=lambda type_=type_: type_
                        ),
                    )
                    for name, type_ in self._columns.items()
                ]
            )
        )


# --- Lakehouse ----------------------------------------------------------------------


@weaver_test()
def test_a_table_clustered_as_its_row_says_costs_one_read_and_no_write():
    # Delta quotes a name that needs it; the dictionary row does not.
    spark = _Spark(["`Order Date`", "Region"])

    assert reconcile_clustering(spark, TABLE, ["Order Date", "Region"]) == (None, None)
    assert spark.statements == [f"DESCRIBE DETAIL {TABLE}"]


@weaver_test()
def test_an_unclustered_table_is_clustered_then_optimised_once():
    spark = _Spark([])

    assert reconcile_clustering(spark, TABLE, ["Order Date"]) == ("clustering", None)
    assert spark.statements == [
        f"DESCRIBE DETAIL {TABLE}",
        f"ALTER TABLE {TABLE} CLUSTER BY (`Order Date`)",
        f"OPTIMIZE {TABLE}",
    ]


@weaver_test()
@pytest.mark.parametrize(
    "clustered, declared",
    [(["Region"], ["Order Date"]), (["Region", "OrderId"], ["OrderId", "Region"])],
    ids=["other columns", "another order"],
)
def test_a_table_clustered_otherwise_is_optimised_in_full(clustered, declared):
    spark = _Spark(clustered)

    assert reconcile_clustering(spark, TABLE, declared) == ("clustering", None)
    assert spark.statements[1].startswith(f"ALTER TABLE {TABLE} CLUSTER BY (")
    assert spark.statements[2:] == [f"OPTIMIZE {TABLE} FULL"]


@weaver_test()
def test_an_empty_row_removes_the_clustering_and_rewrites_nothing():
    spark = _Spark(["Region"])

    assert reconcile_clustering(spark, TABLE, []) == ("clustering", None)
    assert spark.statements == [
        f"DESCRIBE DETAIL {TABLE}",
        f"ALTER TABLE {TABLE} CLUSTER BY NONE",
    ]


@weaver_test()
@pytest.mark.parametrize(
    "declared, message",
    [
        (["Missing"], "could not be clustered by (Missing): it has no column Missing"),
        (["Flag"], "a Lakehouse cannot cluster by its type, boolean"),
    ],
)
def test_a_column_the_table_cannot_be_clustered_by_is_reported_and_not_altered(
    declared, message
):
    spark = _Spark([])

    repaired, failed = reconcile_clustering(spark, TABLE, declared)

    assert repaired is None and message in failed
    assert not [s for s in spark.statements if s.startswith(("ALTER", "OPTIMIZE"))]


@weaver_test()
@pytest.mark.parametrize("failing", ["DESCRIBE DETAIL", "ALTER TABLE", "OPTIMIZE"])
def test_a_statement_the_engine_refuses_is_reported_and_never_raised(failing):
    """Clustering changes no row, so it never costs a load."""

    spark = _Spark([], failing=failing)

    repaired, failed = reconcile_clustering(spark, TABLE, ["Region"])

    assert repaired is None
    assert failed == (
        f"{TABLE} could not be clustered by (Region): "
        "RuntimeError: the engine refused it"
    )


# --- the Lakehouse load reads its row from the catalogue it runs against -----------


COUNTRY_COLUMNS = {"Code": "string", "Name": "string"}


class _Country(Table):
    def _document(self):
        from weaver.declaration.metadata import PYTHON, parse_document

        return parse_document(
            "Table ID: Sales.Country\n\nDescription: Countries.\n\n"
            "Lineage: Seeded once.\n\nPrimary key: Code\n\nIncremental: true\n\n"
            "Schema:\n  Code: string\n  Name: string\n",
            language=PYTHON,
        )

    def read(self):
        # An incremental load with no work, so the repair is all that runs.
        return None, None


def _catalogue(*keys: tuple[str, str]) -> Catalogue:
    """``never("Sales.Country")`` with these ``(key type, column set)`` rows."""

    base = never("Sales.Country", target="LH")
    ((owner, tables),) = base.rows.items()
    rows = tuple(
        {
            "item_type": owner.item_type,
            "item_name": owner.item_name,
            "schema_name": "Tables/Sales",
            "object_name": "Country",
            "key_type": key_type,
            "column_set": column_set,
            "signature": "s",
        }
        for key_type, column_set in keys
    )
    return Catalogue(
        MappingProxyType({owner: MappingProxyType({**tables, "KeyDictionary": rows})}),
        writer=Recording(),
    )


class Sales__Country(_Country):
    pass


def _loaded(tmp_path, catalogue, spark, **load):
    lakehouse = replace(
        mounted_lakehouse("LH", tmp_path), destination=FabricSparkTarget("Demo", "LH")
    )
    table = Sales__Country(spark, lakehouse=lakehouse)
    return table.with_catalogue(catalogue)._load(**load), table


@weaver_test()
@pytest.mark.parametrize(
    "keys, declared",
    [
        ((), None),
        (((KEY_PRIMARY, "Code"),), None),
        (((KEY_CLUSTER, ""),), ()),
        (((KEY_PRIMARY, "Code"), (KEY_CLUSTER, "Code, Name")), ("Code", "Name")),
    ],
    ids=["no rows", "a key and no clustering", "an empty row", "two columns"],
)
def test_the_catalogue_says_what_a_table_is_clustered_by(keys, declared):
    catalogue = _catalogue(*keys)

    assert catalogue.clustering(identity("Sales.Country")) == declared


@weaver_test()
def test_a_table_with_no_clustering_row_is_not_read(tmp_path):
    """A deleted header says nothing about the table, and costs nothing."""

    spark = _Spark(["Name"])

    result, _table = _loaded(tmp_path, _catalogue((KEY_PRIMARY, "Code")), spark)

    assert result.succeeded
    assert (result.repaired, result.repair_error) == (None, None)
    assert spark.statements == []


@weaver_test()
def test_a_load_repairs_the_clustering_before_it_reads_and_says_so(tmp_path):
    spark = _Spark([], columns=COUNTRY_COLUMNS)

    result, table = _loaded(tmp_path, _catalogue((KEY_CLUSTER, "Name")), spark)

    target = table.lakehouse.qualify("Sales", "Country")
    assert spark.statements == [
        f"DESCRIBE DETAIL {target}",
        f"ALTER TABLE {target} CLUSTER BY (`Name`)",
        f"OPTIMIZE {target}",
    ]
    assert result.succeeded and result.repaired == "clustering"
    assert result.repaired_clustering()
    # A repair does not keep a clean load from establishing its bookmark.
    assert result.bookmark_datetime is not None


@weaver_test()
def test_a_reload_empties_the_table_before_it_repairs_the_clustering(tmp_path):
    """OPTIMIZE then rewrites no row the reload deletes."""

    spark = _Spark([], columns=COUNTRY_COLUMNS)

    result, table = _loaded(
        tmp_path, _catalogue((KEY_CLUSTER, "Name")), spark, reload=True
    )

    target = table.lakehouse.qualify("Sales", "Country")
    assert spark.statements == [
        f"DELETE FROM {target}",
        f"DESCRIBE DETAIL {target}",
        f"ALTER TABLE {target} CLUSTER BY (`Name`)",
        f"OPTIMIZE {target}",
    ]
    assert result.succeeded and result.repaired == "clustering"


@weaver_test()
def test_a_repair_that_fails_does_not_fail_the_load(tmp_path):
    spark = _Spark([], failing="ALTER TABLE", columns=COUNTRY_COLUMNS)

    result, _table = _loaded(tmp_path, _catalogue((KEY_CLUSTER, "Name")), spark)

    assert result.succeeded and result.repaired is None
    assert "could not be clustered by (Name)" in result.repair_error


@weaver_test()
def test_a_standalone_load_reads_the_key_dictionary_too():
    from weaver.runtime.anchor import ANCHOR_TABLES

    assert "KeyDictionary" in ANCHOR_TABLES


# --- Warehouse: what the procedure is written to do ---------------------------------


def _fragment(name: str) -> str:
    return standard_fragment("Warehouse")[f"programmables/{name}"].decode("utf-8")


@weaver_test()
def test_one_dictionary_read_fetches_the_key_and_the_clustering():
    """A read of a user table is what a call costs, so there is one."""

    text = _fragment("_.Reconcile keys.sql")
    body = text[text.index("create or alter procedure") :]

    assert body.count("from [_].[KeyDictionary]") == 1
    assert "[Key type] in (N'Primary key', N'Cluster by')" in body
    # A row with an empty column set is a row: it is counted, not read as null.
    assert "@weaver_cluster_rows = sum(" in body
    # The system views are read through sp_executesql, never beside the table.
    assert "data_clustering_ordinal > 0" in body
    static = body[: body.index("set @weaver_statement = N'select @constraint")]
    assert "sys." not in static.replace("exec sys.sp_executesql", "")


@weaver_test()
def test_a_difference_is_one_transaction_that_copies_swaps_and_keys_again():
    text = _fragment("_.Reconcile keys.sql")
    swap = text[
        text.index("if coalesce(@weaver_cluster_rows, 0) > 0") : text.index(
            "if @weaver_declared is null or @weaver_installed = @weaver_declared"
        )
    ]
    order = [
        "begin transaction;",
        "N'create table '",
        "exec sp_rename @weaver_table, @weaver_replaced_name;",
        "exec sp_rename @weaver_statement, @weaver_object;",
        "N'drop table '",
        "N' add constraint ['",
        "commit transaction;",
        "set @repaired = case",
    ]
    positions = [swap.index(step) for step in order]

    assert positions == sorted(positions)
    # The copy takes the declared key, so a wrong key is reported repaired too.
    assert "then 'clustering, primary key' else 'clustering' end;" in swap
    # An empty column set copies into a table with no cluster clause.
    assert "case when coalesce(@weaver_cluster, N'') = N'' then N''" in swap
    # The copy has no constraint: it takes the declared key, or the one it had.
    assert "set @weaver_key = coalesce(@weaver_declared, @weaver_installed);" in swap


@weaver_test()
def test_a_swap_that_fails_rolls_back_reports_and_lets_the_load_go_on():
    text = _fragment("_.Reconcile keys.sql")
    swap = text[
        text.index("if coalesce(@weaver_cluster_rows, 0) > 0") : text.index(
            "if @weaver_declared is null or @weaver_installed = @weaver_declared"
        )
    ]
    caught = swap[swap.index("begin catch") :]

    assert "rollback transaction;" in caught
    assert "set @repair_error = " in caught
    assert "throw" not in caught
    # Only a key that cannot be built stops a load.
    assert text.count("throw 51040") == 1
    assert text.index("throw 51040") > text.index("set @repair_error = ")


@weaver_test()
def test_the_working_names_stay_in_the_schema_and_inside_the_name_limit():
    text = _fragment("_.Reconcile keys.sql")

    assert "N'weaver_cluster_' + @weaver_digest" in text
    assert "N'weaver_replaced_' + @weaver_digest" in text
    assert "declare @weaver_digest varchar(16)" in text
    assert len("weaver_replaced_") + 16 <= 128


@weaver_test()
def test_the_hand_entry_point_passes_the_repair_through_and_records_it():
    text = _fragment("_.Load.sql")

    assert "N', @weaver_repaired = @weaver_repaired output'" in text
    assert "N', @weaver_repair_error = @weaver_repair_error output'" in text
    assert "@weaver_repaired = @repaired output," in text
    assert "@weaver_repair_error = @repair_error output;" in text
    assert "'Repaired before the load: ' + @repaired" in text


# --- what a run says about a repair ---------------------------------------------------

NODE = SimpleNamespace(
    node_id="Warehouse/Reporting_WH/Sales.Customer", primitive_kind=WAREHOUSE_PROCEDURE
)


@weaver_test()
def test_a_repair_is_an_info_message_and_part_of_the_progress_note():
    result = LoadResult(succeeded=True, rows_read=3, repaired="clustering, primary key")

    outcome = settle(NODE, returned=result)

    (message,) = outcome.messages
    assert (message.severity, message.code) == ("info", LOAD_REPAIRED)
    assert message.message == (
        "Warehouse/Reporting_WH/Sales.Customer had its clustering and primary "
        "key repaired before the load"
    )
    assert rows_moved(result) == "read 3, +0 ~0 -0 !0, repaired clustering, primary key"
    assert rows_moved(LoadResult(succeeded=True)) == "read 0, +0 ~0 -0 !0"


@weaver_test()
def test_a_repair_that_was_not_made_is_a_warning_on_a_load_that_succeeded():
    result = LoadResult(
        succeeded=True,
        repair_error="Sales.Customer could not be clustered by (Region): no such column",
    )

    outcome = settle(NODE, returned=result)

    (message,) = outcome.messages
    assert outcome.status == "succeeded"
    assert (message.severity, message.code) == ("warning", LOAD_REPAIR_FAILED)
    assert message.message.endswith(
        "was loaded without a repair: Sales.Customer could not be clustered by "
        "(Region): no such column"
    )


@weaver_test()
def test_a_failed_load_says_its_failure_before_its_repair():
    """``_.Log.[Message]`` is the first message, and the failure is the news."""

    result = LoadResult.failure("the source was unreachable")
    result = LoadResult.from_row({**result.as_row(), "repaired": "clustering"})

    outcome = settle(NODE, returned=result)

    assert [message.severity for message in outcome.messages] == ["error", "info"]


@weaver_test()
def test_the_repair_travels_in_the_result_row():
    result = LoadResult(succeeded=True, repaired="clustering", repair_error=None)

    assert LoadResult.from_row(result.as_row()) == result
    # A row written before a load reported repairs says nothing about one.
    row = result.as_row()
    del row["repaired"], row["repair_error"]
    assert LoadResult.from_row(row).repaired is None
    assert not LoadResult.from_row(row).repaired_clustering()
    assert not LoadResult(succeeded=True, repaired="primary key").repaired_clustering()
