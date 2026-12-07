"""What a tracked Lakehouse Table's load submits.

A tracked Table keeps the row a load replaces or removes, ended, beside its
current rows. Classification is an untracked load's, read against the current
rows only, and the write is one merge that ends and opens rows. The recording
double of ``test_delta_load_execution_boundary`` answers the cardinalities a
test sets and evaluates nothing, so what is asserted is the text submitted;
what it means is proved in Fabric, in ``tests/fabric/test_track_changes_journey.py``.
"""

from __future__ import annotations

import pytest
from support.weaver_test import weaver_test
from test_delta_load_execution_boundary import (
    BUSY,
    CLAIMED,
    NO_OP,
    TARGET_COLUMNS,
    _contract,
    _Lakehouse,
    _load,
    _refused,
    _Spark,
    _Staged,
    _target_counts,
)

from weaver.runtime.table_load import clear_table, load_table

TARGET = "`lh`.`DWG`.`Customer`"
LIVE = "CAST('9999-12-31 23:59:59.999999' AS TIMESTAMP)"
#: The target as a tracked load compares with it: its current rows.
CURRENT = f"(SELECT * FROM {TARGET} WHERE `row_delete_datetime` = {LIVE})"


def _tracked(**overrides):
    return _contract(tracked=True, **overrides)


def _changes(spark) -> str:
    return next(one for one in spark.statements if "weaver_proposed AS (" in one)


# --- every comparison reads current rows -----------------------------------------


@weaver_test()
def test_a_full_load_classifies_against_the_current_rows():
    spark, _result = _load(BUSY, contract=_tracked())

    changes = _changes(spark)
    assert f"FULL OUTER JOIN {CURRENT} AS t" in changes
    assert f"{TARGET} AS t" not in changes
    # A changed key's new row carries its current row's insert datetime.
    assert "t.`row_insert_datetime` AS `__weaver_current_insert`\n" in changes


@weaver_test()
def test_an_incremental_load_classifies_against_the_current_rows():
    spark, _result = _load(dict(NO_OP, inserted=1), contract=_tracked(incremental=True))

    changes = _changes(spark)
    assert (
        "t.`row_insert_datetime` AS `__weaver_current_insert` "
        f"FROM {CURRENT} AS t\n    LEFT SEMI JOIN weaver_proposed AS p"
    ) in changes
    # Carried out of the narrowed target, so a key with no current row has none.
    assert "q.`row_signature`, t.`__weaver_current_insert`\n" in changes.replace(
        "t.`row_insert_datetime` AS `__weaver_current_insert`\nFROM",
        "t.`__weaver_current_insert`\nFROM",
    )


@weaver_test()
def test_a_delete_claim_is_narrowed_to_keys_with_a_current_row():
    spark, result = _load(
        CLAIMED,
        contract=_tracked(incremental=True),
        deletes=_Staged(("Customer id",)),
    )

    assert result.rows_deleted == 2
    claim = next(
        one for one in spark.statements if one.startswith("SELECT t.`Customer")
    )
    assert f"FROM {CURRENT} AS t JOIN (SELECT DISTINCT `Customer id`" in claim


@weaver_test()
def test_a_unique_keys_holder_is_looked_for_among_current_rows():
    spark, _result = _load(
        CLAIMED,
        contract=_tracked(incremental=True, unique_keys=(("Email",),)),
        deletes=_Staged(("Customer id",)),
    )

    conflicts = next(one for one in spark.statements if "weaver_merge_conflict" in one)
    assert f"JOIN {CURRENT} AS holder" in conflicts
    assert f"JOIN {TARGET} AS holder" not in conflicts


@weaver_test()
def test_the_stability_gate_counts_current_rows():
    spark = _refused(
        dict(BUSY, deleted=9, target=10),
        contract=_tracked(delete_threshold=1, stability_rows=1),
    )

    assert _target_counts(spark) == [f"SELECT count(*) AS n FROM {CURRENT}"]
    # A refused load ends no row and opens none.
    assert spark.mutations == []
    assert spark.leaked == []


@weaver_test()
def test_no_ended_row_is_read_by_any_statement_but_the_write():
    """Every read of the target but its shape and its file count is filtered."""

    spark, _result = _load(
        dict(CLAIMED, target=1000),
        contract=_tracked(
            incremental=True,
            unique_keys=(("Email",),),
            delete_threshold=1,
            stability_rows=1,
        ),
        deletes=_Staged(("Customer id",)),
    )

    # The claim, the changes, the holder and the count: each read was asked.
    assert sum(CURRENT in one for one in spark.statements) == 4
    for statement in spark.statements:
        if statement.startswith((f"MERGE INTO {TARGET}", "DESCRIBE DETAIL")):
            continue
        assert statement.count(TARGET) == statement.count(CURRENT), statement


# --- the write -------------------------------------------------------------------


@weaver_test()
def test_a_tracked_load_is_one_merge_that_ends_and_opens_rows():
    spark, result = _load(BUSY, contract=_tracked())

    (written,) = spark.mutations
    source, clauses = written.split(") AS chg\n")
    assert source.startswith(f"MERGE INTO {TARGET} AS t\nUSING (")
    opened, ended = source.split("\nUNION ALL\n")
    # New and changed keys open a row, with every column.
    assert opened.startswith(
        "MERGE INTO `lh`.`DWG`.`Customer` AS t\nUSING (SELECT 'open' AS "
        "`__weaver_role`, c.`Customer id`, c.`Customer name`, c.`Email`, "
        "c.`row_signature`, c.`__weaver_current_insert` FROM weaver_change_"
    )
    assert opened.endswith("WHERE c.`__weaver_operation` IN ('I', 'U')")
    # Changed and removed keys end one, as keys alone.
    assert ended.startswith(
        "SELECT 'end' AS `__weaver_role`, d.`Customer id`, NULL AS `Customer name`, "
        "NULL AS `Email`, NULL AS `row_signature`, NULL AS `__weaver_current_insert` "
        "FROM weaver_change_"
    )
    assert ended.endswith("WHERE d.`__weaver_operation` IN ('U', 'D')")
    assert clauses == (
        "   ON chg.`__weaver_role` = 'end' AND chg.`Customer id` = t.`Customer id`\n"
        f"  AND t.`row_delete_datetime` = {LIVE}\n"
        "WHEN MATCHED THEN UPDATE SET t.`row_delete_datetime` = current_timestamp()\n"
        "WHEN NOT MATCHED AND chg.`__weaver_role` = 'open' THEN INSERT "
        "(`Customer id`, `Customer name`, `Email`, `row_signature`, "
        "`row_insert_datetime`, `row_update_datetime`, `row_delete_datetime`)\n"
        "     VALUES (chg.`Customer id`, chg.`Customer name`, chg.`Email`, "
        "chg.`row_signature`, "
        "coalesce(chg.`__weaver_current_insert`, current_timestamp()), "
        f"current_timestamp(), {LIVE})"
    )
    assert result.succeeded


@weaver_test()
def test_the_write_deletes_no_row_and_overwrites_none():
    spark, _result = _load(BUSY, contract=_tracked())

    (written,) = spark.mutations
    assert "THEN DELETE" not in written
    assert written.count("UPDATE SET") == 1
    assert not [one for one in spark.statements if one.startswith("DELETE FROM")]


@weaver_test()
def test_an_incremental_claim_ends_its_keys_in_the_same_merge():
    spark, result = _load(
        CLAIMED,
        contract=_tracked(incremental=True),
        deletes=_Staged(("Customer id",)),
    )

    assert result.rows_deleted == 2
    (written,) = spark.mutations
    source = written.split(") AS chg\n")[0]
    _opened, changed, claimed = source.split("\nUNION ALL\n")
    assert changed.endswith("WHERE d.`__weaver_operation` IN ('U', 'D')")
    assert claimed.startswith("SELECT 'end' AS `__weaver_role`, d.`Customer id`,")
    assert "FROM weaver_delete_" in claimed and "WHERE" not in claimed


@weaver_test()
def test_the_statistics_are_the_keys_the_load_classified():
    """Logical counts: an ended row and its replacement are one update."""

    spark, result = _load(
        dict(BUSY, inserted=4, updated=3, deleted=2), contract=_tracked()
    )

    assert (result.rows_inserted, result.rows_updated, result.rows_deleted) == (4, 3, 2)
    # One grouped pass over the classification, and nothing recounted.
    assert _target_counts(spark) == []


@weaver_test()
def test_a_load_that_changes_nothing_writes_nothing():
    spark, result = _load(NO_OP, contract=_tracked())

    assert result.succeeded and spark.mutations == []
    assert (result.rows_inserted, result.rows_updated, result.rows_deleted) == (0, 0, 0)


@weaver_test()
def test_the_identity_column_is_left_to_delta():
    spark = _Spark(
        counts=BUSY, target_columns=(("Customer key", "bigint"), *TARGET_COLUMNS)
    )

    load_table(
        spark,
        contract=_tracked(identity_column="Customer key"),
        lakehouse=_Lakehouse(),
        staging_frame=_Staged(),
    )

    assert "Customer key" not in "\n".join(spark.statements)


@weaver_test()
def test_an_empty_target_takes_staging_as_one_append():
    """No files means no current row and no ended one, so nothing is compared."""

    spark, result = _load({**BUSY, "files": 0}, contract=_tracked())

    (written,) = spark.mutations
    assert written.startswith(f"INSERT INTO {TARGET}")
    assert result.rows_inserted == BUSY["staging"]
    assert not [one for one in spark.statements if CURRENT in one]


@weaver_test()
@pytest.mark.parametrize("gate", ["conflict", "stability"])
def test_a_refused_load_writes_nothing(gate):
    if gate == "conflict":
        spark = _refused(
            dict(CLAIMED, conflicts=1),
            contract=_tracked(incremental=True, unique_keys=(("Email",),)),
            deletes=_Staged(("Customer id",)),
            match="declared unique key",
        )
    else:
        spark = _refused(
            dict(BUSY, updated=9, target=10),
            contract=_tracked(update_threshold=1, stability_rows=1),
        )
    assert spark.mutations == []


# --- reload ----------------------------------------------------------------------


@weaver_test()
def test_a_reload_empties_a_tracked_table_of_every_row():
    """One unqualified delete: ended rows go with the current ones."""

    spark = _Spark()
    clear_table(spark, contract=_tracked(), lakehouse=_Lakehouse())
    assert spark.statements == [f"DELETE FROM {TARGET}"]


# --- an untracked table -----------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("incremental", [False, True])
def test_an_untracked_load_compares_with_the_whole_target(incremental):
    spark, _result = _load(
        dict(CLAIMED if incremental else BUSY, target=1000),
        contract=_contract(
            incremental=incremental,
            unique_keys=(("Email",),),
            delete_threshold=1,
            stability_rows=1,
        ),
        deletes=_Staged(("Customer id",)) if incremental else None,
    )

    submitted = "\n".join(spark.statements)
    assert CURRENT not in submitted
    assert "__weaver_current_insert" not in submitted
    assert "__weaver_role" not in submitted
