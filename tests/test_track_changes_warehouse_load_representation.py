"""The load procedure generated for a tracked Warehouse table, as text.

A tracked table keeps the row a load replaces or removes, ended. Its procedure
has the keyed load's order and gates, reads the table's current rows wherever
it compares with it, and writes in one transaction that ends and inserts rows.
What the procedure does is proved by running it, in
``tests/fabric/test_track_changes_journey.py``; what is established here is
what was generated.
"""

from __future__ import annotations

import re

import pytest
from support.generated_load import procedure
from support.weaver_test import weaver_test

from weaver.declaration import read_source_document
from weaver.declaration.model import WAREHOUSE, WeaverItemId

REPORTING = WeaverItemId("Warehouse", "Reporting")
IS_CURRENT = "[Row delete datetime] = @weaver_live_datetime"

HEADER = (
    "Table ID: Sales.Order\n\nDescription: Orders.\n\nLineage: The sales system.\n\n"
    "Dependencies: []\n\nPrimary key: OrderId\n\n"
)
FULL = "select OrderId, Reference, Amount from Sales.Landing;\n"
CLAIMING = FULL + "\nselect OrderId from Sales.Removed;\n"
INCREMENTAL = "Incremental: true\n\n"
UNIQUE = "Unique keys:\n  - Reference\n\n"


def _procedure(extra="", body=FULL, *, tracked=True) -> str:
    header = HEADER + ("Track changes: true\n\n" if tracked else "") + extra
    source = read_source_document(
        "Sales.Order.sql", f"/*\n{header}*/\n{body}".encode(), WAREHOUSE
    )
    return procedure(source.create_load(item=REPORTING).payload.decode())


def _flat(sql: str) -> str:
    return re.sub(r"\s+", " ", sql)


CASES = {
    "full": ("", FULL),
    "incremental": (INCREMENTAL, FULL),
    "claiming": (INCREMENTAL, CLAIMING),
    "unique key": (INCREMENTAL + UNIQUE, CLAIMING),
}


# --- every comparison reads current rows -----------------------------------------


@weaver_test()
@pytest.mark.parametrize("case", CASES)
def test_every_read_of_the_target_is_of_its_current_rows(case):
    """But the write, the reload and the name the procedure is given."""

    sql = _flat(_procedure(*CASES[case]))
    reads = [
        match.start()
        for match in re.finditer(r"(?:from|join) \[Sales\]\.\[Order\]", sql)
    ]
    assert reads
    for at in reads:
        statement = sql[at : sql.index(";", at)]
        if sql[:at].endswith("delete "):
            # The reload, which empties the table of every row.
            assert statement == "from [Sales].[Order]"
            continue
        assert IS_CURRENT in statement, statement


@weaver_test()
def test_the_stability_gate_counts_current_rows():
    sql = _flat(_procedure())
    assert (
        "select @weaver_target_rows = count(*) from [Sales].[Order] "
        f"where {IS_CURRENT};"
    ) in sql
    # The empty-target shortcut asks the same question: no current row.
    assert "if @weaver_target_rows = 0 begin" in sql


@weaver_test()
def test_change_detection_joins_the_current_row_and_carries_its_insert_datetime():
    sql = _flat(_procedure())
    join = (
        f"left join [Sales].[Order] as t on q.[OrderId] = t.[OrderId] and t.{IS_CURRENT} "
        "where t.[OrderId] is null or q.[Row signature] <> t.[Row signature]"
    )
    # Both the signed-copy route and the one that signs as it reads.
    assert sql.count(join) == 2
    assert (
        sql.count("t.[Row insert datetime] as [_Current row insert datetime] from") == 2
    )


@weaver_test()
def test_an_absent_key_is_removed_only_while_it_has_a_current_row():
    sql = _flat(_procedure())
    assert (
        "create table [Sales].[Order_Delete] as select t.[OrderId] "
        f"from [Sales].[Order] as t where t.{IS_CURRENT} and not exists ("
    ) in sql


@weaver_test()
def test_a_delete_claim_is_narrowed_to_keys_with_a_current_row():
    sql = _flat(_procedure(INCREMENTAL, CLAIMING))
    assert (
        "select distinct c.[OrderId] from [Sales].[Order] as c "
        "inner join #weaver_delete_claim_Sales_Order as d "
        f"on d.[OrderId] = c.[OrderId] and c.{IS_CURRENT} where not ("
    ) in sql


@weaver_test()
def test_a_unique_keys_holder_is_a_current_row():
    sql = _flat(_procedure(INCREMENTAL + UNIQUE, CLAIMING))
    assert (
        "inner join [Sales].[Order] as holder on holder.[Reference] = u.[Reference] "
        f"and (holder.[OrderId] <> u.[OrderId]) and holder.{IS_CURRENT} where"
    ) in sql


# --- the write -------------------------------------------------------------------


def _write(sql: str) -> str:
    return sql[sql.index("begin try") : sql.index("end catch;")]


@weaver_test()
@pytest.mark.parametrize("case", CASES)
def test_the_write_is_one_transaction_that_rolls_back_and_rethrows(case):
    sql = _flat(_procedure(*CASES[case]))
    assert sql.count("begin transaction;") == sql.count("commit transaction;") == 1
    write = _write(sql)
    steps = [
        "begin try begin transaction;",
        "update c set c.[Row delete datetime] = @weaver_load_datetime",
        "insert into [Sales].[Order] (",
        "commit transaction; end try begin catch "
        "if @@trancount > 0 rollback transaction; throw;",
    ]
    positions = [write.index(step) for step in steps]
    assert positions == sorted(positions)
    # Every gate has returned or thrown before the transaction opens.
    gates = [at.start() for at in re.finditer(r"throw 510\d\d", sql)]
    assert gates and max(gates) < sql.index("begin try")


@weaver_test()
def test_a_changed_keys_current_row_is_ended_and_its_new_row_inserted():
    write = _write(_flat(_procedure()))
    assert (
        "update c set c.[Row delete datetime] = @weaver_load_datetime "
        "from [Sales].[Order] as c "
        "inner join [Sales].[Order_Upsert] as u on c.[OrderId] = u.[OrderId] "
        f"where u.[_Is new row] = 0 and c.{IS_CURRENT};"
    ) in write
    # New and changed keys alike: nothing narrows the insert to new keys.
    assert (
        "select __UPSERT_SELECT_COLUMNS__ , u.[Row signature] "
        ", coalesce(u.[_Current row insert datetime], @weaver_load_datetime) "
        ", @weaver_load_datetime , @weaver_live_datetime "
        "from [Sales].[Order_Upsert] as u;"
    ) in write


@weaver_test()
@pytest.mark.parametrize("case", ["full", "claiming"])
def test_a_removed_keys_current_row_is_ended(case):
    write = _write(_flat(_procedure(*CASES[case])))
    assert (
        "update c set c.[Row delete datetime] = @weaver_load_datetime "
        "from [Sales].[Order] as c inner join [Sales].[Order_Delete] as d "
        f"on d.[OrderId] = c.[OrderId] where c.{IS_CURRENT}; "
        "set @weaver_rows_deleted = @@rowcount;"
    ) in write


@weaver_test()
def test_an_incremental_load_with_no_claim_ends_no_absent_key():
    write = _write(_flat(_procedure(INCREMENTAL)))
    assert write.count("update c set") == 1
    assert "[Order_Delete]" not in write


@weaver_test()
@pytest.mark.parametrize("case", CASES)
def test_no_row_is_deleted_or_overwritten(case):
    sql = _procedure(*CASES[case])
    assert "__UPDATE_SET_COLUMNS__" not in sql
    assert "[Row update datetime] = " not in sql
    # The one delete of the target is the reload's.
    deletes = re.findall(r"delete\s+(?:c\s+)?from \[Sales\]\.\[Order\]", sql)
    assert len(deletes) == 1
    assert "delete c" not in sql


@weaver_test()
@pytest.mark.parametrize("case", CASES)
def test_the_statistics_are_keys_and_the_table_is_not_recounted(case):
    sql = _flat(_procedure(*CASES[case]))
    write = _write(sql)
    assert "set @weaver_rows_updated = @@rowcount;" in write
    assert "set @weaver_rows_inserted = @@rowcount - @weaver_rows_updated;" in write
    # An untracked load reads what the table lost from its cardinality. A
    # tracked table loses no row, so that count would always be zero.
    assert "@weaver_target_before +" not in sql
    assert "-- Counted where the load ended the rows" in sql


# --- reload ----------------------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("case", CASES)
def test_a_reload_empties_the_table_of_every_row(case):
    sql = _flat(_procedure(*CASES[case]))
    assert "if @reload = 1 begin delete from [Sales].[Order]; end;" in sql
    # Before the staging query, and so before anything compares.
    assert sql.index("delete from [Sales].[Order];") < sql.index("[Order_Staging]")


# --- an untracked table -----------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("case", CASES)
def test_an_untracked_table_has_none_of_it(case):
    sql = _procedure(*CASES[case], tracked=False)
    assert IS_CURRENT not in _flat(sql)
    assert "begin transaction" not in sql
    assert "_Current row insert datetime" not in sql
